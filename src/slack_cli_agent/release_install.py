"""Installs a released wheel into an immutable per-bot directory and switches the bot to it.

Each bot keeps `<state>/releases/<version>/` (a venv with the wheel installed, never
edited afterwards) and a `<state>/current` symlink naming the one in service. A switch
or a rollback only re-points the link and restarts, so a running process and the files
it reads at request time can never come from different commits.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TextIO

from .build_stamp import build_version
from .config.profile import Profile
from .core.errors import AgentError
from .reliability.bootrecord import read_boot_record

DEFAULT_REPO = os.environ.get("SCA_RELEASE_REPO") or "tael/slack-cli-agent"
TAG_PREFIX = "build-"
CONSTRAINTS_ASSET = "constraints.txt"
MIN_PREFIX = 12
ROLES = ("worker", "ingress")
_HEX = re.compile(r"[0-9a-f]+")
_API_TIMEOUT_SEC = 30
_DOWNLOAD_TIMEOUT_SEC = 300
_INSTALL_TIMEOUT_SEC = 900
_PROBE_TIMEOUT_SEC = 60


@dataclass(frozen=True)
class BotTarget:
    name: str
    state_dir: Path
    launch_label: str
    roles: tuple[str, ...] = ROLES

    @property
    def supervisor_label(self) -> str:
        return f"{self.launch_label}.supervisor"

    @property
    def releases_dir(self) -> Path:
        return self.state_dir / "releases"

    @property
    def current_link(self) -> Path:
        return self.state_dir / "current"

    def boot_path(self, role: str) -> Path:
        return self.state_dir / f"{role}.boot.json"


class Installer(Protocol):
    def install(self, release_dir: Path, wheel: Path, constraints: Path) -> None: ...

    def installed_commit(self, release_dir: Path) -> str: ...


def release_dir_name(commit: str) -> str:
    return build_version(commit)


def resolve_commit_prefix(spec: str) -> str:
    """A commit or a `build-<commit>` tag as a lowercase hex prefix long enough to be unambiguous."""
    text = spec.strip().lower().removeprefix(TAG_PREFIX)
    if len(text) < MIN_PREFIX or len(text) > 40 or not _HEX.fullmatch(text):
        raise AgentError(
            f"대상 커밋을 알 수 없다 : {spec!r}. 커밋 해시 {MIN_PREFIX}자리 이상이나 {TAG_PREFIX}<해시> 태그를 준다"
        )
    return text


def pick_assets(release: dict[str, Any]) -> tuple[str, str, str]:
    """(wheel name, wheel url, constraints url). GitHub may rewrite characters in asset names, so match by suffix."""
    wheel_name = wheel = constraints = ""
    for asset in release.get("assets", []):
        name = str(asset.get("name", ""))
        url = str(asset.get("browser_download_url", ""))
        if name.endswith(".whl"):
            wheel_name, wheel = name, url
        elif name == CONSTRAINTS_ASSET:
            constraints = url
    if not wheel or not constraints:
        raise AgentError(f"릴리스에 wheel 과 {CONSTRAINTS_ASSET} 자산이 둘 다 있어야 한다")
    if "/" in wheel_name or "\\" in wheel_name:
        raise AgentError(f"자산 이름에 경로 구분자가 있다 : {wheel_name!r}")
    return wheel_name, wheel, constraints


def _get(url: str, timeout: int) -> bytes:
    if not url.startswith("https://"):
        raise AgentError(f"https 가 아닌 주소는 받지 않는다 : {url}")
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data: bytes = response.read()
            return data
    except OSError as exc:
        raise AgentError(f"내려받지 못했다 : {url} ({exc})") from exc


def fetch_release(repo: str, prefix: str, dest: Path) -> tuple[Path, Path]:
    tag = f"{TAG_PREFIX}{prefix[:MIN_PREFIX]}"
    meta = json.loads(_get(f"https://api.github.com/repos/{repo}/releases/tags/{tag}", _API_TIMEOUT_SEC))
    wheel_name, wheel_url, constraints_url = pick_assets(meta)
    dest.mkdir(parents=True, exist_ok=True)
    wheel = dest / wheel_name
    constraints = dest / CONSTRAINTS_ASSET
    wheel.write_bytes(_get(wheel_url, _DOWNLOAD_TIMEOUT_SEC))
    constraints.write_bytes(_get(constraints_url, _DOWNLOAD_TIMEOUT_SEC))
    return wheel, constraints


class PipInstaller:
    """A venv per release; the wheel goes in as a normal install, never editable."""

    def install(self, release_dir: Path, wheel: Path, constraints: Path) -> None:
        self._run([sys.executable, "-m", "venv", str(release_dir)])
        self._run(
            [
                str(release_dir / "bin" / "python"), "-m", "pip", "install",
                "--disable-pip-version-check", "--constraint", str(constraints), str(wheel),
            ]
        )

    def installed_commit(self, release_dir: Path) -> str:
        probe = "from slack_cli_agent.core.source_state import installed_commit; print(installed_commit())"
        try:
            done = subprocess.run(
                [str(release_dir / "bin" / "python"), "-I", "-c", probe],
                capture_output=True, text=True, stdin=subprocess.DEVNULL,
                timeout=_PROBE_TIMEOUT_SEC, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return done.stdout.strip() if done.returncode == 0 else ""

    @staticmethod
    def _run(argv: list[str]) -> None:
        try:
            done = subprocess.run(
                argv, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                timeout=_INSTALL_TIMEOUT_SEC, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise AgentError(f"설치 명령이 실패했다 : {' '.join(argv[:4])} ({exc})") from exc
        if done.returncode != 0:
            raise AgentError(f"설치 명령이 실패했다 : {' '.join(argv[:4])}\n{done.stderr.strip()[-800:]}")


def launchd_loaded_labels() -> set[str]:
    try:
        done = subprocess.run(
            ["launchctl", "list"], capture_output=True, text=True, stdin=subprocess.DEVNULL,
            timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AgentError(f"launchd 목록을 읽지 못했다 : {exc}") from exc
    if done.returncode != 0:
        raise AgentError("launchd 목록을 읽지 못했다")
    return {line.split("\t")[-1].strip() for line in done.stdout.splitlines()[1:] if line.strip()}


def discover_targets(
    search_dirs: Sequence[Path],
    names: Sequence[str] | None,
    loaded_labels: Callable[[], set[str]] = launchd_loaded_labels,
) -> list[BotTarget]:
    """Bots named explicitly, or every profile whose worker service launchd has loaded.

    A profile that fails to load stops the run: skipping it would leave a live bot on the old commit.
    """
    chosen = list(names) if names is not None else Profile.discover(search_dirs)
    found: list[BotTarget] = []
    for name in chosen:
        profile = Profile.load(name, search_dirs)
        found.append(
            BotTarget(name=profile.name, state_dir=profile.state_dir.expanduser(), launch_label=profile.launch_label)
        )
    if names is not None:
        return found
    loaded = loaded_labels()
    return [bot for bot in found if f"{bot.launch_label}.{bot.roles[0]}" in loaded]


def _swap_link(link: Path, target: Path) -> None:
    if link.exists() and not link.is_symlink():
        raise AgentError(f"{link} 가 심링크가 아니다. 사람이 먼저 치워야 한다")
    staging = link.with_name(f"{link.name}.new-{os.getpid()}")
    staging.unlink(missing_ok=True)
    staging.symlink_to(target)
    os.replace(staging, link)


class ReleaseSwitcher:
    def __init__(
        self,
        *,
        installer: Installer,
        kickstart: Callable[[str], bool],
        out: TextIO,
        confirm_timeout_sec: float,
        poll_sec: float = 3.0,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self._installer = installer
        self._kickstart = kickstart
        self._out = out
        self._timeout = confirm_timeout_sec
        self._poll = poll_sec
        self._sleep = sleep
        self._monotonic = monotonic
        self._wall = wall

    def _say(self, text: str) -> None:
        print(text, file=self._out, flush=True)

    def switch(self, bots: Sequence[BotTarget], prefix: str, wheel: Path, constraints: Path) -> bool:
        """Installs for every bot first, so a bad install leaves all links alone, then moves bots one by one."""
        name = release_dir_name(prefix)
        planned = [(bot, self._ensure_release(bot, name, prefix, wheel, constraints)) for bot in bots]
        return all(self._move(bot, release) for bot, release in planned)

    def rollback(self, bots: Sequence[BotTarget], release_name: str) -> bool:
        planned = []
        for bot in bots:
            release = bot.releases_dir / release_name
            if not release.is_dir():
                raise AgentError(f"{bot.name} : 그런 릴리스 디렉터리가 없다 : {release}")
            planned.append((bot, release))
        return all(self._move(bot, release) for bot, release in planned)

    def _ensure_release(self, bot: BotTarget, name: str, prefix: str, wheel: Path, constraints: Path) -> Path:
        release = bot.releases_dir / name
        if release.exists():
            found = self._installer.installed_commit(release)
            if not found.startswith(prefix):
                raise AgentError(
                    f"{bot.name} : 이미 있는 릴리스 디렉터리의 커밋이 대상과 다르다 : "
                    f"{release} ({found[:12] or '없음'})"
                )
            self._say(f"{bot.name} : 설치된 릴리스를 그대로 쓴다 {name}")
            return release
        bot.releases_dir.mkdir(parents=True, exist_ok=True)
        try:
            self._installer.install(release, wheel, constraints)
            found = self._installer.installed_commit(release)
        except AgentError:
            shutil.rmtree(release, ignore_errors=True)
            raise
        if not found.startswith(prefix):
            shutil.rmtree(release, ignore_errors=True)
            raise AgentError(
                f"{bot.name} : 설치된 커밋이 대상과 다르다 : 기대 {prefix[:12]}, 설치 {found[:12] or '없음'}"
            )
        self._say(f"{bot.name} : 설치했다 {name}")
        return release

    def _move(self, bot: BotTarget, release: Path) -> bool:
        expected = self._installer.installed_commit(release)
        if not expected:
            raise AgentError(f"{bot.name} : 릴리스의 커밋을 읽지 못했다 : {release}")
        previous = bot.current_link.resolve().name if bot.current_link.is_symlink() else "없음"
        _swap_link(bot.current_link, Path("releases") / release.name)
        self._say(f"{bot.name} : current {previous} -> {release.name}")
        started = self._wall()
        if not self._kickstart(bot.supervisor_label):
            self._say(f"{bot.name} : 감독 재기동 요청이 거부됐다. 옛 감독이 계속 돈다")
        for role in bot.roles:
            label = f"{bot.launch_label}.{role}"
            if not self._kickstart(label):
                return self._fail(bot, previous, f"재기동 요청이 거부됐다 : {label}")
        problem = self._confirm(bot, expected, started)
        if problem:
            return self._fail(bot, previous, problem)
        self._say(f"{bot.name} : 기동 확인 {expected[:12]}")
        return True

    def _fail(self, bot: BotTarget, previous: str, problem: str) -> bool:
        self._say(f"{bot.name} : 실패 - {problem}")
        if previous != "없음":
            self._say(f"{bot.name} : 되돌리려면 release --rollback {previous} --profile {bot.name}")
        self._say("남은 봇은 건드리지 않고 멈춘다")
        return False

    def _confirm(self, bot: BotTarget, expected: str, started: float) -> str:
        """Empty when every role booted `expected`. Judged by the commit the process recorded, not by any report."""
        deadline = self._monotonic() + self._timeout
        while True:
            waiting = []
            for role in bot.roles:
                record = read_boot_record(bot.boot_path(role))
                if record is None or record.started_at < started:
                    waiting.append(role)
                elif record.head != expected:
                    return f"{role} 기동 커밋이 대상과 다르다 : 기대 {expected[:12]}, 기동 {record.head[:12] or '없음'}"
            if not waiting:
                return ""
            if self._monotonic() >= deadline:
                return f"기동 기록이 갱신되지 않았다 : {', '.join(waiting)}"
            self._sleep(self._poll)
