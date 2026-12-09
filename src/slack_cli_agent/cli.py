"""Single entry point CLI.

Subcommands are classes sharing the `CliCommand` contract instead of an
if/elif dispatch. Commands that spawn long-running processes take an
application factory; the default factory imports `core.application` lazily
so importing this module alone doesn't pull in the Slack SDK, which would
otherwise block subcommands (like preflight) that don't need it.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import webbrowser
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, ClassVar, Protocol, TextIO, runtime_checkable

from .config.channel import ChannelRegistry
from .config.operator_mcp import inherit_operator_mcp
from .config.paths import StatePaths, default_profile_dirs, default_profile_write_dir
from .config.profile import Profile, validate_profile_name
from .core.errors import AgentError, ConfigError
from .core.lifecycle import GracefulShutdown, SignalRegister
from .core.secrets import contains_secret, redact
from .core.source_state import installed_commit, record_boot_commit
from .preflight.suite import PreflightSuite
from .release_install import (
    DEFAULT_REPO,
    Installer,
    PipInstaller,
    ReleaseSwitcher,
    discover_targets,
    fetch_release,
    resolve_commit_prefix,
)
from .reliability.gitcheckout import git_in, head_and_dirty, install_root
from .reliability.pidfile import PidFile
from .slack.credentials import (
    APP_TOKEN_ENV,
    BOT_TOKEN_ENV,
    CredentialResolver,
    resolver_for,
)
from .slack.web_client import web_client
from .storage.database import Database


class CliCommand(ABC):
    name: ClassVar[str]
    help: ClassVar[str] = ""

    @abstractmethod
    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        pass

    @abstractmethod
    def execute(self, args: argparse.Namespace, stdout: TextIO) -> int:
        pass


def _search_dirs(given: list[str] | None) -> list[Path]:
    """One resolution for every command that takes --profile-dir."""
    if given:
        return [Path(p).expanduser() for p in given]
    return list(default_profile_dirs())


class ProfileAwareCommand(CliCommand):
    """Shared `--profile`/`--profile-dir` handling.

    Handled once here so concrete commands only ever deal with an
    already-loaded `Profile`.
    """

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--profile", required=True, help="프로필 이름")
        parser.add_argument(
            "--profile-dir",
            action="append",
            default=None,
            help=(
                "프로필 파일(<이름>.json)을 찾을 디렉터리. 여러 번 줄 수 있다. "
                "기본은 $SLACK_CLI_AGENT_PROFILE_DIR, 사용자 설정 디렉터리, 현재 디렉터리 순"
            ),
        )
        self.add_command_arguments(parser)

    @abstractmethod
    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Command-specific arguments; leave the body empty if there are none."""

    def execute(self, args: argparse.Namespace, stdout: TextIO) -> int:
        search_dirs = _search_dirs(args.profile_dir)
        profile = inherit_operator_mcp(Profile.load(args.profile, search_dirs))
        return self.execute_with_profile(profile, args, stdout)

    @abstractmethod
    def execute_with_profile(
        self, profile: Profile, args: argparse.Namespace, stdout: TextIO
    ) -> int:
        pass


#: Boot refused for a config reason. sysexits.h EX_CONFIG. run.sh turns this
#: into a block marker and the plist's PathState stops the restart loop.
BLOCKED_EXIT = 78


class PreflightGatedServiceCommand(ProfileAwareCommand):
    """Boot gate for the long-running services.

    Subclasses implement `run_service` only. The gate runs before anything a
    service would touch — no application, no gateway, no signal handler — so a
    misconfigured profile refuses to boot rather than failing per request.

    The suite is injected so a test can state the verdict it wants without
    building a profile that happens to pass every real check.
    """

    #: Checked at the gate rather than where they're used: a worker without a
    #: bot token assembles fine and only fails at its first Slack call, which
    #: looks to launchd like a healthy process and never triggers a restart.
    required_tokens: ClassVar[tuple[str, ...]] = ()

    def __init__(
        self, preflight_suite_factory: Callable[[], PreflightSuite] = PreflightSuite
    ) -> None:
        self._preflight_suite_factory = preflight_suite_factory
        self._resolver_cache: CredentialResolver | None = None

    def resolver(self, profile: Profile) -> CredentialResolver:
        """One resolver per run: it reads the credentials file once, so two of
        them could take the two tokens from different versions of that file."""
        if self._resolver_cache is None:
            self._resolver_cache = resolver_for(profile)
        return self._resolver_cache

    def check_tokens(self, profile: Profile, args: argparse.Namespace) -> None:
        resolver = self.resolver(profile)
        token_readers = {
            "bot": ("봇 토큰", BOT_TOKEN_ENV, resolver.bot_token),
            "app": ("앱 토큰", APP_TOKEN_ENV, resolver.app_token),
        }
        given = {"app": getattr(args, "app_token", None)}
        for name in self.required_tokens:
            label, env_name, read = token_readers[name]
            if not read(given.get(name)):
                raise ConfigError(
                    f"{label}이 없다. 환경변수 {env_name} 또는 "
                    f"{redact(str(profile.credentials_file or profile.paths.credentials))} "
                    "를 채워야 기동한다"
                )

    def execute_with_profile(
        self, profile: Profile, args: argparse.Namespace, stdout: TextIO
    ) -> int:
        suite = self._preflight_suite_factory()
        report = suite.run(profile)
        # Printed on the way through as well: if only failures were logged, a
        # single old failure line would read as the state of everything after it.
        suite.report_to(report, stdout)
        # Flushed here because under launchd stdout is a file, so it block
        # buffers; a service that then runs for days never writes the verdict.
        stdout.flush()
        if not report.bootable:
            return BLOCKED_EXIT
        # After the suite, so a profile that is broken in several ways reports
        # every check before stopping at the credentials.
        self.check_tokens(profile, args)
        # The commit the loaded modules came from, so a failure after a branch
        # switch in an editable tree can name that as the reason.
        record_boot_commit()
        return self.run_service(profile, args, stdout)

    @abstractmethod
    def run_service(self, profile: Profile, args: argparse.Namespace, stdout: TextIO) -> int:
        pass


class PreflightCommand(ProfileAwareCommand):
    """Runs pre-boot checks.

    Syntax checks and unit tests run outside this process via `pytest`;
    this only answers whether the profile can boot right now.
    """

    name: ClassVar[str] = "preflight"
    help: ClassVar[str] = "기동 전 점검을 실행한다"

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--required-prompt",
            action="append",
            default=[],
            help="있어야 하는 프롬프트 이름. 여러 번 줄 수 있다",
        )
        parser.add_argument(
            "--extra-workdir",
            action="append",
            default=[],
            help="작업 자리 점검에 추가로 넣을 하위 디렉터리 이름. 여러 번 줄 수 있다",
        )

    def execute_with_profile(
        self, profile: Profile, args: argparse.Namespace, stdout: TextIO
    ) -> int:
        suite = PreflightSuite(
            required_prompts=args.required_prompt,
            extra_workdirs=args.extra_workdir,
        )
        report = suite.run(profile)
        suite.report_to(report, stdout)
        return 0 if report.bootable else BLOCKED_EXIT


class MigrateCommand(ProfileAwareCommand):
    """Applies DB schema migrations, decoupled from boot so they can be applied ahead of time."""

    name: ClassVar[str] = "migrate"
    help: ClassVar[str] = "DB 마이그레이션을 실행한다"

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        return

    def execute_with_profile(
        self, profile: Profile, args: argparse.Namespace, stdout: TextIO
    ) -> int:
        db = Database(profile.paths.database)
        try:
            before = int(db.connect().execute("PRAGMA user_version").fetchone()[0])
            after = db.migrate()
            if before == after:
                print(f"이미 최신입니다 (버전 {after})", file=stdout)
            else:
                print(f"마이그레이션을 적용했습니다 (버전 {before} -> {after})", file=stdout)
        finally:
            db.close()
        return 0


class ChannelsCommand(ProfileAwareCommand):
    name: ClassVar[str] = "channels"
    help: ClassVar[str] = "등록된 채널 목록을 본다"

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        return

    def execute_with_profile(
        self, profile: Profile, args: argparse.Namespace, stdout: TextIO
    ) -> int:
        registry = ChannelRegistry(profile.paths.channels)
        channels = registry.all()
        if not channels:
            print("등록된 채널이 없다", file=stdout)
            return 0
        for channel_id, config in channels.items():
            print(f"{channel_id} : {config.name} (모드 {config.mode})", file=stdout)
        return 0


class SecureInputCommand(ProfileAwareCommand):
    name: ClassVar[str] = "secure-input"
    help: ClassVar[str] = "소유자에게 보안 입력 버튼을 올린다. 입력 값은 키체인 <프로필 이름>/<대상> 에 저장된다"

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("target", help="키체인 항목 이름(<프로필 이름>/<대상>). 영문·숫자·점·밑줄·하이픈")
        parser.add_argument("--channel", default="", help="버튼을 올릴 채널. 비우면 소유자 DM")
        parser.add_argument("--thread", default="", help="스레드 ts")
        parser.add_argument("--prompt", default="", help="버튼 위에 보일 안내 문구")

    def execute_with_profile(
        self, profile: Profile, args: argparse.Namespace, stdout: TextIO
    ) -> int:
        from .config.settings import RuntimeSettings
        from .slack.secure_input import post_request, valid_target

        if not RuntimeSettings().override(profile.settings_override).secure_input:
            raise ConfigError("이 프로필은 secure_input 이 꺼져 있다")
        if not valid_target(args.target):
            raise ConfigError("대상 이름은 영문·숫자·점·밑줄·하이픈 64자 이하")
        client = web_client(resolver_for(profile).bot_token())
        channel = args.channel
        if not channel:
            opened = client.conversations_open(users=profile.owner_user_id)
            channel = str((opened.get("channel") or {}).get("id") or "")
        if not channel:
            raise AgentError("소유자 DM 방을 찾지 못했다")
        ts = post_request(client, channel, args.thread, args.target, prompt=args.prompt)
        print(f"요청 게시 : channel={channel} ts={ts} target={args.target}", file=stdout)
        return 0


class SecureRevealCommand(ProfileAwareCommand):
    name: ClassVar[str] = "secure-reveal"
    help: ClassVar[str] = "소유자에게 키체인 값 보기 버튼을 올린다. 값은 팝업에만 보이고 채팅에 남지 않는다"

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("target", help="키체인 항목 이름(<프로필 이름>/<대상>)")
        parser.add_argument("--account", default="value", help="키체인 계정 이름. 기본 value")
        parser.add_argument("--channel", default="", help="버튼을 올릴 채널. 비우면 소유자 DM")
        parser.add_argument("--thread", default="", help="스레드 ts")
        parser.add_argument("--prompt", default="", help="버튼 위에 보일 안내 문구")

    def execute_with_profile(
        self, profile: Profile, args: argparse.Namespace, stdout: TextIO
    ) -> int:
        from .config.settings import RuntimeSettings
        from .slack.secure_input import post_reveal, valid_account, valid_target

        if not RuntimeSettings().override(profile.settings_override).secure_input:
            raise ConfigError("이 프로필은 secure_input 이 꺼져 있다")
        if not valid_target(args.target) or not valid_account(args.account):
            raise ConfigError("대상 또는 계정 이름 형식이 맞지 않는다")
        client = web_client(resolver_for(profile).bot_token())
        channel = args.channel
        if not channel:
            opened = client.conversations_open(users=profile.owner_user_id)
            channel = str((opened.get("channel") or {}).get("id") or "")
        if not channel:
            raise AgentError("소유자 DM 방을 찾지 못했다")
        ts = post_reveal(
            client, channel, args.thread, args.target, account=args.account, prompt=args.prompt
        )
        print(f"요청 게시 : channel={channel} ts={ts} target={args.target}", file=stdout)
        return 0


class LinkButtonCommand(ProfileAwareCommand):
    name: ClassVar[str] = "link-button"
    help: ClassVar[str] = "스레드에 링크 열기 버튼을 올린다. 버튼을 누르면 주소가 브라우저로 열린다"

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("url", help="http 또는 https 주소")
        parser.add_argument("--label", default="링크 열기", help="버튼 문구")
        parser.add_argument("--channel", default="", help="버튼을 올릴 채널. 비우면 소유자 DM")
        parser.add_argument("--thread", default="", help="스레드 ts")

    def execute_with_profile(
        self, profile: Profile, args: argparse.Namespace, stdout: TextIO
    ) -> int:
        from .slack.link_button import post_link_button, valid_url

        if not valid_url(args.url):
            raise ConfigError("링크는 http 또는 https 주소여야 한다")
        client = web_client(resolver_for(profile).bot_token())
        channel = args.channel
        if not channel:
            opened = client.conversations_open(users=profile.owner_user_id)
            channel = str((opened.get("channel") or {}).get("id") or "")
        if not channel:
            raise AgentError("소유자 DM 방을 찾지 못했다")
        ts = post_link_button(client, channel, args.thread, args.url, args.label)
        print(f"버튼 게시 : channel={channel} ts={ts}", file=stdout)
        return 0


def default_work_root(name: str) -> Path:
    """Where the engine runs, outside $HOME.

    A work directory under $HOME pulls the user's global instructions into
    every turn, so the boot gate refuses it. The default has to satisfy that
    or a fresh install is blocked before its first request.
    """
    return Path("/Users/Shared") / f"{name}-work"


def _profile_skeleton(name: str, state_dir: Path, work_root: Path) -> dict[str, Any]:
    return {
        "name": name,
        "display_name": name,
        "primary_engine": {
            "type": "claude",
            "binary": "~/.local/bin/claude",
            "model": "",
        },
        "state_dir": str(state_dir),
        "work_root": str(work_root),
        "owner_user_id": "",
        "troubleshoot_channel": "",
        "plugins": [],
    }


class InitCommand(CliCommand):
    """First-run scaffolding: a profile skeleton plus the state directory layout.

    Never overwrites an existing file or directory's contents — running this
    again after hand edits, or after a package upgrade, must be a no-op on
    anything already there.
    """

    name: ClassVar[str] = "init"
    help: ClassVar[str] = "프로필 뼈대와 상태 디렉터리 구조를 만든다"

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--name",
            required=True,
            help="봇 이름. 프로필 파일 이름과 상태 디렉터리 기본값에 쓰인다",
        )
        parser.add_argument(
            "--profile-dir",
            default=None,
            help=(
                "프로필 파일(<이름>.json)을 만들 디렉터리. "
                "기본은 $SLACK_CLI_AGENT_PROFILE_DIR 의 첫 경로, 없으면 사용자 설정 디렉터리"
            ),
        )
        parser.add_argument(
            "--state-dir",
            default=None,
            help="상태 디렉터리 경로. 기본은 ~/.<이름>",
        )
        parser.add_argument(
            "--work-root",
            default=None,
            help="엔진이 도는 작업 자리. 홈 밖이어야 한다. 기본은 /Users/Shared/<이름>-work",
        )

    def execute(self, args: argparse.Namespace, stdout: TextIO) -> int:
        name = validate_profile_name(args.name)
        profile_dir = (
            Path(args.profile_dir).expanduser() if args.profile_dir else default_profile_write_dir()
        )
        state_dir = (
            Path(args.state_dir).expanduser() if args.state_dir else StatePaths.for_bot(name).root
        )
        work_root = Path(args.work_root).expanduser() if args.work_root else default_work_root(name)
        # state_dir goes into the profile JSON verbatim, so this is the same
        # rule Profile.from_dict applies, enforced before the write rather
        # than at every print below.
        for label, value in (
            ("--profile-dir", str(profile_dir)),
            ("--state-dir", str(state_dir)),
            ("--work-root", str(work_root)),
        ):
            if contains_secret(value):
                raise ConfigError(f"{label} 에 토큰이 들어 있다 : {redact(value)}")

        created: list[str] = []
        skipped: list[str] = []

        profile_dir.mkdir(parents=True, exist_ok=True)
        profile_path = profile_dir / f"{name}.json"
        if profile_path.exists():
            skipped.append(f"프로필 파일 : {profile_path}")
        else:
            skeleton = json.dumps(
                _profile_skeleton(name, state_dir, work_root), ensure_ascii=False, indent=2
            )
            profile_path.write_text(skeleton + "\n", encoding="utf-8")
            created.append(f"프로필 파일 : {profile_path}")

        paths = StatePaths(state_dir)
        for label, path in (
            ("상태 디렉터리", paths.root),
            ("프롬프트 디렉터리", paths.prompts),
            ("페르소나 디렉터리", paths.persona),
            ("사람이 쓰는 지식 디렉터리", paths.knowledge),
            ("학습이 쌓는 지식 디렉터리", paths.learned),
            ("엔진 디렉터리", paths.engine_dir),
            # Created, not just written into the profile: the gate checks the
            # directory exists, so a path alone still blocks boot.
            ("작업 자리", work_root),
        ):
            if path.is_dir():
                skipped.append(f"{label} : {path}")
            else:
                path.mkdir(parents=True, exist_ok=True)
                created.append(f"{label} : {path}")

        print("만든 것", file=stdout)
        for line in created:
            print(f"- {line}", file=stdout)
        if not created:
            print("- 없음. 전부 이미 있었다", file=stdout)

        print("건너뛰었다 (이미 있어서 그대로 두었다)", file=stdout)
        for line in skipped:
            print(f"- {line}", file=stdout)
        if not skipped:
            print("- 없음", file=stdout)

        print(file=stdout)
        print("다음에 채워야 할 값", file=stdout)
        print(
            f"- {profile_path} 의 owner_user_id, troubleshoot_channel, primary_engine", file=stdout
        )
        print(
            f"- 슬랙 토큰. 환경변수 SLACK_BOT_TOKEN, SLACK_APP_TOKEN 이나 "
            f"{paths.credentials} 에 넣는다",
            file=stdout,
        )
        print("  자격 파일은 권한을 600 으로 두고, 다음 기동부터 적용된다", file=stdout)
        print(
            f"- {paths.prompts} 아래 조직 고유 프롬프트. 없으면 패키지 기본 프롬프트를 쓴다",
            file=stdout,
        )
        return 0


ApplicationFactory = Callable[[Profile, CredentialResolver], Any]
"""Produces an application object exposing `ingress()`, `gateway()`,
`worker(worker_id=...)`, `channel_ids()`, and `close()`.

Takes the resolver rather than building one: each resolver caches the
credentials file on its own, so a command that already read a token would
otherwise get the rest from a second read of a file that may have changed.
"""


def _default_application(profile: Profile, resolver: CredentialResolver) -> Any:
    from .core.application import Application  # lazy import; the Slack SDK only gets pulled in here

    return Application.from_profile(profile, resolver=resolver)


class IngressCommand(PreflightGatedServiceCommand):
    name: ClassVar[str] = "ingress"
    help: ClassVar[str] = "슬랙 이벤트 접수 프로세스를 띄운다"

    def __init__(
        self,
        application_factory: ApplicationFactory | None = None,
        preflight_suite_factory: Callable[[], PreflightSuite] = PreflightSuite,
    ) -> None:
        super().__init__(preflight_suite_factory)
        self._factory = application_factory or _default_application

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--app-token",
            default=None,
            help=(
                "슬랙 앱 토큰. 없으면 환경변수 SLACK_APP_TOKEN, 그다음 자격 파일을 쓴다. "
                "셸 이력에 남으므로 일회성 진단용이다"
            ),
        )

    required_tokens: ClassVar[tuple[str, ...]] = ("app", "bot")

    def run_service(self, profile: Profile, args: argparse.Namespace, stdout: TextIO) -> int:
        resolver = self.resolver(profile)
        token = resolver.app_token(args.app_token)
        app = self._factory(profile, resolver)
        # Records this process's PID so an operator (and the watchdog) can tell
        # a live socket process from a dead state directory, and from the worker.
        with PidFile(
            profile.paths.pid_file("ingress"),
            boot_record=profile.paths.boot_record("ingress"),
            head=_installed_head,
        ):
            try:
                gateway = app.gateway()
                if not app.identity.known:
                    logging.getLogger(__name__).warning(
                        "봇 신원을 기동 때 확정하지 못했다. 첫 이벤트에서 다시 조회한다"
                    )
                app.ingress().register(gateway)
                # Must be enabled before start: the socket connection only exists in
                # this process, so a drop would otherwise go unnoticed.
                app.connection_watch()
                with app.ingress_services(app.self_restarter()):
                    gateway.start(token)
            finally:
                app.close()
        return 0


class WorkerCommand(PreflightGatedServiceCommand):
    name: ClassVar[str] = "worker"
    help: ClassVar[str] = "작업 큐를 소비하는 워커 프로세스를 띄운다"

    def __init__(
        self,
        application_factory: ApplicationFactory | None = None,
        signal_register: SignalRegister = signal.signal,
        preflight_suite_factory: Callable[[], PreflightSuite] = PreflightSuite,
    ) -> None:
        super().__init__(preflight_suite_factory)
        self._factory = application_factory or _default_application
        # Injected so tests don't install a handler on the real process's signals.
        self._signal_register = signal_register

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--worker-id", default="worker", help="이 워커를 구분할 이름")
        parser.add_argument("--once", action="store_true", help="한 번만 처리하고 끝난다")
        parser.add_argument(
            "--no-catch-up",
            dest="catch_up",
            action="store_false",
            help="--once 실행에서 처리 전 캐치업을 건너뛴다. 상시 실행의 기동 캐치업은 주기 실행기가 맡는다",
        )
        parser.set_defaults(catch_up=True)

    required_tokens: ClassVar[tuple[str, ...]] = ("bot",)

    def run_service(self, profile: Profile, args: argparse.Namespace, stdout: TextIO) -> int:
        app = self._factory(profile, self.resolver(profile))
        worker = app.worker(worker_id=args.worker_id)
        # Waits for in-flight work on shutdown; without this, SIGTERM kills the
        # process mid-request and the job stays stuck in the queue until the
        # next worker's stall timeout.
        shutdown = GracefulShutdown(
            worker.inflight,
            app.settings.shutdown_grace_sec,
            signal_register=self._signal_register,
            # Recorded so a state-file reader can tell a shutting-down process
            # from a dead one.
            on_shutdown_start=lambda inflight: app.mark_shutting_down(),
            # The turn that asked for this restart is waited on for its grace
            # only, or the restart and that turn wait on each other.
            discount=getattr(worker, "restart_requester_discount", None),
        )
        shutdown.register()
        # One file per worker id, so two workers (or a worker and the ingress)
        # don't overwrite each other's record.
        try:
            with PidFile(
                profile.paths.pid_file(args.worker_id),
                boot_record=profile.paths.boot_record(args.worker_id),
                head=_installed_head,
            ), app.worker_services(worker):
                worker.reclaim()
                # A mention that arrives during a restart doesn't replay as a
                # socket event, so the startup_catchup runner in
                # worker_services sweeps on its first tick. --once has no loop
                # for the runner to feed, so it still sweeps here.
                if args.once and args.catch_up:
                    worker.catch_up(app.channel_ids())
                try:
                    if args.once:
                        worker.run_once()
                    else:
                        # The worker owns the retry loop; looping run_once()
                        # here would busy-poll SQLite when the queue is empty.
                        worker.run_forever(lambda: shutdown.is_shutting_down)
                except KeyboardInterrupt:
                    pass
        finally:
            worker.shutdown()
            app.close()
        return 0


class LearnCommand(ProfileAwareCommand):
    """Runs the same batch the worker's periodic runner uses, so a manual
    run can't diverge from the scheduled one."""

    name: ClassVar[str] = "learn"
    help: ClassVar[str] = "하루치 응답 기록을 분석해 학습 제안을 만들고 반영한다"

    def __init__(self, application_factory: ApplicationFactory | None = None) -> None:
        self._factory = application_factory or _default_application

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--day",
            default=None,
            help="분석할 날짜(YYYY-MM-DD). 안 주면 오늘을 분석한다",
        )

    def execute_with_profile(
        self, profile: Profile, args: argparse.Namespace, stdout: TextIO
    ) -> int:
        app = self._factory(profile, resolver_for(profile))
        try:
            report = app.learning_batch().run(args.day)
        finally:
            app.close()
        if not report.ran:
            print(f"{report.day} 학습 배치를 실행하지 않았다 : {report.reason}", file=stdout)
            return 1
        where = ", ".join(f"{k} {v}건" for k, v in report.applied.items()) or "없음"
        print(f"{report.day} 학습 배치를 마쳤다. 반영 : {where}", file=stdout)
        if not report.notified:
            print("소유자에게 알리지 못했다. 반영은 끝났다.", file=stdout)
        return 0


class RewriteCommand(ProfileAwareCommand):
    """Rewrites one message this bot already posted.

    Rendering goes through `MessagePublisher.update()`, the same object that
    posted the original, so the correction is rendered in the channel's own
    mode rather than in whatever this command guessed.
    """

    name: ClassVar[str] = "rewrite"
    help: ClassVar[str] = "이미 올린 메시지를 교정본 파일 내용으로 바꿔 쓴다"

    def __init__(self, application_factory: ApplicationFactory | None = None) -> None:
        self._factory = application_factory or _default_application

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--channel", required=True, help="고칠 메시지가 있는 채널 ID")
        parser.add_argument(
            "--update",
            required=True,
            metavar="TS",
            help="고칠 메시지의 ts. 이 명령은 갱신만 한다. 새 메시지는 올리지 않는다",
        )
        parser.add_argument("file", help="교정본 마크다운 파일 경로")

    def execute_with_profile(
        self, profile: Profile, args: argparse.Namespace, stdout: TextIO
    ) -> int:
        path = Path(args.file).expanduser()
        try:
            body = path.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"교정본 파일을 읽지 못했다 : {path} ({exc})", file=stdout)
            return 2

        # The channel's notation decides between markdown blocks and plain
        # mrkdwn. Guessing it would render the correction differently from the
        # message it replaces, so an unregistered channel is refused instead.
        config = ChannelRegistry(profile.paths.channels).get(args.channel)
        if config is None:
            print(f"등록되지 않은 채널이라 표기 규약을 모른다 : {args.channel}", file=stdout)
            return 2

        app = self._factory(profile, resolver_for(profile))
        try:
            blocks = app.publisher().update(
                args.channel, args.update, body, rich=config.rich
            )
        except AgentError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=stdout)
            return 2
        finally:
            app.close()
        print(
            json.dumps(
                {
                    "ok": True,
                    "channel": args.channel,
                    "ts": args.update,
                    "blocks": blocks,
                },
                ensure_ascii=False,
            ),
            file=stdout,
        )
        return 0


@runtime_checkable
class ServerLike(Protocol):
    """What WebCommand needs from a server.

    Declared here so mypy checks the real server against it: a test double that
    grows a method the real class lacks otherwise passes every test and fails on
    the first real run.
    """

    @property
    def port(self) -> int: ...

    def start(self) -> None: ...

    def serve_forever(self) -> None: ...

    def stop(self) -> None: ...


ConsoleFactory = Callable[[Sequence[Path], int], ServerLike]


def _default_console(search_dirs: Sequence[Path], port: int) -> ServerLike:
    from .web.console import WebConsole

    return WebConsole(search_dirs).server(port=port)


class WebCommand(CliCommand):
    """One server covers every profile: per-bot servers would force the operator to
    remember which port belongs to which bot.
    """

    name: ClassVar[str] = "web"
    help: ClassVar[str] = "설정과 지표를 보는 웹 콘솔을 띄운다"

    def __init__(self, console_factory: ConsoleFactory | None = None) -> None:
        self._factory = console_factory or _default_console

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--profile-dir",
            action="append",
            default=None,
            help=(
                "프로필 파일(<이름>.json)을 찾을 디렉터리. 여러 번 줄 수 있다. "
                "기본은 $SLACK_CLI_AGENT_PROFILE_DIR, 사용자 설정 디렉터리, 현재 디렉터리 순"
            ),
        )
        parser.add_argument("--port", type=int, default=8787, help="열 포트. 기본 8787")
        parser.add_argument("--open", action="store_true", help="브라우저도 함께 연다")

    def execute(self, args: argparse.Namespace, stdout: TextIO) -> int:
        search_dirs = _search_dirs(args.profile_dir)
        server = self._factory(search_dirs, args.port)
        server.start()
        url = f"http://127.0.0.1:{server.port}/"
        print(f"콘솔을 열었습니다 : {url}", file=stdout)
        print("멈추려면 Ctrl-C 를 누르세요.", file=stdout)
        if args.open:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.stop()
        return 0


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
    """Posts the restart report to the admin channel (troubleshoot_channel),
    falling back to the owner DM when it is unset or the post fails."""
    owner = _owner_dm_sender(profile)

    def send(text: str) -> None:
        channel = profile.troubleshoot_channel
        if channel:
            try:
                web_client(resolver_for(profile).bot_token()).chat_postMessage(
                    channel=channel, text=text
                )
                return
            except Exception:  # fall back to the owner DM so the report is not lost
                logging.getLogger(__name__).exception(
                    "admin 채널 재기동 보고 실패, 소유자 DM 으로 보낸다"
                )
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

    return ApplySupervisor(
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
        dev_dir=Path(settings.dev_checkout_dir).expanduser() if settings.dev_checkout_dir else None,
    )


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


class SimCommand(ProfileAwareCommand):
    name: ClassVar[str] = "sim"
    help: ClassVar[str] = "슬랙 없이 요청 하나를 운영과 같은 경로로 처리하고 답을 출력한다"

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("text", nargs="?", default=None, help="보낼 말. 없으면 표준입력에서 읽는다")
        parser.add_argument("--channel", default="", help="채널 ID 나 이름. 기본은 channels.json 의 첫 채널")
        parser.add_argument("--thread", default="", help="이어 쓸 스레드 ts")
        parser.add_argument("--continue", dest="continue_last", action="store_true",
                            help="그 채널에서 마지막으로 쓴 스레드에 이어 쓴다")
        parser.add_argument("--user", default="", help="보내는 사람 사용자 ID. 기본은 프로필 소유자")
        parser.add_argument("--no-mention", dest="mention", action="store_false",
                            help="멘션 없이 일반 메시지로 보낸다")
        parser.add_argument("--sim-dir", default=None, help="시뮬레이션 상태 디렉터리. 기본은 <상태 디렉터리>-sim")
        parser.add_argument("--quiet", action="store_true", help="진행 기록 없이 최종 답만 출력한다")
        parser.add_argument("--verbose", action="store_true", help="로그를 파일 대신 stderr 로 낸다")
        parser.add_argument("--timeout", type=float, default=1800.0, help="처리를 기다리는 최대 초")

    def execute_with_profile(self, profile: Profile, args: argparse.Namespace, stdout: TextIO) -> int:
        from .sim.runner import SimRequest, SimRunner, write_result

        text = args.text if args.text is not None else sys.stdin.read()
        if not text.strip():
            print("오류 : 보낼 말이 비어 있다", file=stdout)
            return 2
        runner = SimRunner(
            profile,
            sim_dir=Path(args.sim_dir).expanduser() if args.sim_dir else None,
            out=stdout,
            quiet=args.quiet,
            wait_timeout_sec=args.timeout,
        )
        if not args.verbose:
            _log_to_file(runner.sim_dir / "logs" / "sim.log")
        try:
            result = runner.run(SimRequest(
                text=text.strip(), channel=args.channel, thread_ts=args.thread,
                continue_last=args.continue_last, user=args.user, mention=args.mention,
            ))
        except ValueError as exc:
            print(f"오류 : {exc}", file=stdout)
            return 2
        write_result(result, stdout, runner.sim_dir)
        return 1 if result.timed_out else 0


class ReleaseCommand(CliCommand):
    """Switches bots to a released wheel, or back to an earlier release directory."""

    name: ClassVar[str] = "release"
    help: ClassVar[str] = "릴리스 wheel 을 봇별 불변 디렉터리에 설치하고 current 를 바꿔 재기동한다"

    def __init__(
        self,
        installer: Installer | None = None,
        kickstart: Callable[[str], bool] | None = None,
        fetch: Callable[[str, str, Path], tuple[Path, Path]] | None = None,
    ) -> None:
        self._installer = installer
        self._kickstart = kickstart
        self._fetch = fetch

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.description = (
            "재기동은 진행 중인 턴을 끊는다. 턴 안에서 부르면 재기동이 이 명령까지 죽이므로 "
            "nohup 으로 떼어 돌리고 로그를 본다. 성공은 <역할>.boot.json 의 head 가 대상과 같을 때만이다."
        )
        group = parser.add_mutually_exclusive_group(required=True)
        group.add_argument("--to", help="배포할 커밋(12자리 이상)이나 build-<커밋> 태그")
        group.add_argument(
            "--rollback", metavar="릴리스", help="current 를 되돌릴 릴리스 디렉터리 이름(releases/ 아래)"
        )
        parser.add_argument("--profile", action="append", default=None, help="대상 봇. 여러 번 줄 수 있다")
        parser.add_argument("--all", action="store_true", help="launchd 에 올라 있는 프로필의 봇 전부")
        parser.add_argument("--profile-dir", action="append", default=None, help="프로필 파일을 찾을 디렉터리")
        parser.add_argument("--repo", default=DEFAULT_REPO, help="릴리스를 받을 GitHub 저장소")
        parser.add_argument("--wheel", default=None, help="내려받지 않고 쓸 wheel 파일")
        parser.add_argument("--constraints", default=None, help="내려받지 않고 쓸 constraints 파일")
        parser.add_argument(
            "--confirm-timeout", type=float, default=900.0,
            help="기동 확인을 기다릴 초. 워커가 일을 마치고 내려가므로 길다",
        )

    def execute(self, args: argparse.Namespace, stdout: TextIO) -> int:
        import tempfile

        if not args.profile and not args.all:
            print("오류 : 대상 봇을 --profile <이름> 으로 주거나 --all 을 준다", file=stdout)
            return 2
        if bool(args.wheel) != bool(args.constraints):
            print("오류 : --wheel 과 --constraints 는 함께 준다", file=stdout)
            return 2
        bots = discover_targets(_search_dirs(args.profile_dir), None if args.all else args.profile)
        if not bots:
            print("오류 : launchd 에 올라 있는 봇이 없다", file=stdout)
            return 2
        switcher = ReleaseSwitcher(
            installer=self._installer or PipInstaller(),
            kickstart=self._kickstart or _kickstart,
            out=stdout,
            confirm_timeout_sec=args.confirm_timeout,
        )
        if args.rollback:
            return 0 if switcher.rollback(bots, args.rollback) else 1
        prefix = resolve_commit_prefix(args.to)
        with tempfile.TemporaryDirectory(prefix="sca-release-") as scratch:
            if args.wheel and args.constraints:
                wheel, constraints = Path(args.wheel), Path(args.constraints)
            else:
                wheel, constraints = (self._fetch or fetch_release)(args.repo, prefix, Path(scratch))
            return 0 if switcher.switch(bots, prefix, wheel, constraints) else 1


def _log_to_file(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    for handler in list(root.handlers):
        if isinstance(handler, logging.StreamHandler) and not isinstance(handler, logging.FileHandler):
            root.removeHandler(handler)
    file_handler = logging.FileHandler(path, encoding="utf-8")
    file_handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    root.addHandler(file_handler)


DEFAULT_COMMANDS: tuple[CliCommand, ...] = (
    InitCommand(),
    PreflightCommand(),
    MigrateCommand(),
    ChannelsCommand(),
    SecureInputCommand(),
    SecureRevealCommand(),
    LinkButtonCommand(),
    IngressCommand(),
    WorkerCommand(),
    LearnCommand(),
    RewriteCommand(),
    WebCommand(),
    SuperviseCommand(),
    SimCommand(),
    ReleaseCommand(),
)


class SlackCliAgent:
    def __init__(self, commands: Sequence[CliCommand] | None = None) -> None:
        self._commands = {c.name: c for c in (commands or DEFAULT_COMMANDS)}

    def command_names(self) -> list[str]:
        return list(self._commands)

    def build_parser(self) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(
            prog="slack-cli-agent", description="로컬 CLI 에이전트를 슬랙에 연결하는 범용 어댑터"
        )
        subparsers = parser.add_subparsers(dest="command", required=True)
        for command in self._commands.values():
            sub = subparsers.add_parser(command.name, help=command.help)
            command.add_arguments(sub)
        return parser

    def run(self, argv: Sequence[str] | None = None, stdout: TextIO = sys.stdout) -> int:
        parser = self.build_parser()
        args = parser.parse_args(argv)
        command = self._commands[args.command]
        try:
            return command.execute(args, stdout)
        except ConfigError as exc:
            # Same code the gate uses: a config error is not fixed by starting
            # again, so it has to reach run.sh as a block rather than a crash.
            # Profile loading happens before the gate runs, so this is the only
            # place that can classify it.
            print(f"오류 : {exc}", file=stdout)
            stdout.flush()
            return BLOCKED_EXIT
        except AgentError as exc:
            # Everything else (Slack unreachable, engine failure) may well pass
            # on the next try, so it stays a plain failure and launchd retries.
            print(f"오류 : {exc}", file=stdout)
            return 2


_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s : %(message)s"
_LOG_LEVEL_ENV = "SLACK_CLI_AGENT_LOG_LEVEL"


def configure_logging(source_env: Mapping[str, str] | None = None) -> None:
    """Python's default level is WARNING, so without this every log.info is dropped.
    An existing handler is left alone so a test or host program's setup is not overridden.
    """
    env = os.environ if source_env is None else source_env
    level_name = env.get(_LOG_LEVEL_ENV, "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    if not isinstance(level, int):
        level = logging.INFO
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter(_LOG_FORMAT))
        root.addHandler(handler)
    root.setLevel(level)


def main(argv: Sequence[str] | None = None) -> int:
    configure_logging()
    return SlackCliAgent().run(argv)


if __name__ == "__main__":
    sys.exit(main())
