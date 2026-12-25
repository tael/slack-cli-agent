"""The release switch judges success by the commit a restarted process recorded, not by what it printed.

Nothing here touches launchd, the network or pip: the installer, the launcher and the
asset fetch are stand-ins. The stand-in launcher behaves like a real restart, it boots
from wherever `current` points, so a switch that never re-points the link is also caught.
"""

from __future__ import annotations

import io
import json
import time
import urllib.request
from pathlib import Path

import pytest

from slack_cli_agent.cli import SlackCliAgent
from slack_cli_agent.core.errors import AgentError
from slack_cli_agent.release_install import (
    BotTarget,
    ReleaseSwitcher,
    discover_targets,
    fetch_release,
    pick_assets,
    release_dir_name,
    resolve_commit_prefix,
)

OLD = "a" * 40
NEW = "b" * 40
OTHER = "c" * 40


class FakeInstaller:
    def __init__(self, commit_of_wheel: dict[str, str] | None = None) -> None:
        self.commit_of_wheel = commit_of_wheel or {}
        self.installs: list[Path] = []

    def install(self, release_dir: Path, wheel: Path, constraints: Path) -> None:
        self.installs.append(release_dir)
        release_dir.mkdir(parents=True)
        (release_dir / "COMMIT").write_text(self.commit_of_wheel.get(wheel.name, NEW), encoding="utf-8")

    def installed_commit(self, release_dir: Path) -> str:
        marker = release_dir / "COMMIT"
        return marker.read_text(encoding="utf-8") if marker.is_file() else ""


class FakeLauncher:
    """Restart that boots from `current`, then records what it loaded."""

    def __init__(
        self, installer: FakeInstaller, *, boot_head: str | None = None, refuse: frozenset[str] = frozenset()
    ) -> None:
        self.installer = installer
        self.boot_head = boot_head
        self.refuse = refuse
        self.labels: list[str] = []
        self.states: dict[str, Path] = {}

    def register(self, bot: BotTarget) -> None:
        for role in bot.roles:
            self.states[f"{bot.launch_label}.{role}"] = bot.state_dir

    def kickstart(self, label: str) -> bool:
        self.labels.append(label)
        if label in self.refuse:
            return False
        state = self.states.get(label)
        if state is None:
            return True
        role = label.rsplit(".", 1)[1]
        running = (state / "current").resolve()
        head = self.boot_head if self.boot_head is not None else self.installer.installed_commit(running)
        (state / f"{role}.boot.json").write_text(
            json.dumps({"pid": 1, "started_at": time.time() + 1, "head": head, "dirty": False}), encoding="utf-8"
        )
        return True


def make_bot(tmp_path: Path, name: str = "alpha") -> BotTarget:
    state = tmp_path / f".{name}"
    state.mkdir()
    return BotTarget(name=name, state_dir=state, launch_label=f"local.{name}", roles=("worker", "ingress"))


def seed_old_release(bot: BotTarget, installer: FakeInstaller) -> Path:
    old = bot.state_dir / "releases" / release_dir_name(OLD)
    installer.install(old, Path("old.whl"), Path("c.txt"))
    (old / "COMMIT").write_text(OLD, encoding="utf-8")
    (bot.state_dir / "current").symlink_to(old.relative_to(bot.state_dir))
    return old


def switcher(
    installer: FakeInstaller, launcher: FakeLauncher, out: io.StringIO, timeout: float = 5.0
) -> ReleaseSwitcher:
    return ReleaseSwitcher(
        installer=installer,
        kickstart=launcher.kickstart,
        out=out,
        confirm_timeout_sec=timeout,
        poll_sec=0.0,
        sleep=lambda _sec: None,
    )


def wheel_files(tmp_path: Path) -> tuple[Path, Path]:
    wheel = tmp_path / "pkg-0.1.0-py3-none-any.whl"
    constraints = tmp_path / "constraints.txt"
    wheel.write_bytes(b"")
    constraints.write_text("slack-sdk==3.44.1\n", encoding="utf-8")
    return wheel, constraints


def test_switch_installs_repoints_current_restarts_and_confirms_the_boot_head(tmp_path: Path) -> None:
    installer = FakeInstaller()
    bot = make_bot(tmp_path)
    old = seed_old_release(bot, installer)
    launcher = FakeLauncher(installer)
    launcher.register(bot)
    wheel, constraints = wheel_files(tmp_path)
    out = io.StringIO()

    assert switcher(installer, launcher, out).switch([bot], NEW[:12], wheel, constraints) is True

    new_dir = bot.state_dir / "releases" / release_dir_name(NEW)
    assert (bot.state_dir / "current").resolve() == new_dir.resolve()
    assert old.is_dir()
    assert launcher.labels == ["local.alpha.supervisor", "local.alpha.worker", "local.alpha.ingress"]
    assert json.loads((bot.state_dir / "worker.boot.json").read_text())["head"] == NEW


def test_switch_fails_when_the_restarted_process_booted_a_different_commit(tmp_path: Path) -> None:
    installer = FakeInstaller()
    bot = make_bot(tmp_path)
    seed_old_release(bot, installer)
    launcher = FakeLauncher(installer, boot_head=OLD)
    launcher.register(bot)
    wheel, constraints = wheel_files(tmp_path)
    out = io.StringIO()

    assert switcher(installer, launcher, out).switch([bot], NEW[:12], wheel, constraints) is False

    assert "기동 커밋이 대상과 다르다" in out.getvalue()
    assert OLD[:12] in out.getvalue()


def test_switch_fails_when_a_restart_leaves_the_old_boot_record_in_place(tmp_path: Path) -> None:
    installer = FakeInstaller()
    bot = make_bot(tmp_path)
    seed_old_release(bot, installer)
    for role in bot.roles:
        (bot.state_dir / f"{role}.boot.json").write_text(
            json.dumps({"pid": 1, "started_at": 1.0, "head": NEW, "dirty": False}), encoding="utf-8"
        )
    launcher = FakeLauncher(installer)
    wheel, constraints = wheel_files(tmp_path)
    clock = iter(range(10_000))
    sw = ReleaseSwitcher(
        installer=installer,
        kickstart=launcher.kickstart,
        out=io.StringIO(),
        confirm_timeout_sec=3.0,
        poll_sec=1.0,
        sleep=lambda _sec: None,
        monotonic=lambda: float(next(clock)),
    )

    assert sw.switch([bot], NEW[:12], wheel, constraints) is False


def test_installed_commit_other_than_target_stops_before_any_link_change(tmp_path: Path) -> None:
    installer = FakeInstaller({"pkg-0.1.0-py3-none-any.whl": OTHER})
    bot = make_bot(tmp_path)
    old = seed_old_release(bot, installer)
    launcher = FakeLauncher(installer)
    launcher.register(bot)
    wheel, constraints = wheel_files(tmp_path)

    with pytest.raises(AgentError, match="설치된 커밋이 대상과 다르다"):
        switcher(installer, launcher, io.StringIO()).switch([bot], NEW[:12], wheel, constraints)

    assert (bot.state_dir / "current").resolve() == old.resolve()
    assert launcher.labels == []
    assert not (bot.state_dir / "releases" / release_dir_name(NEW)).exists()


def test_one_bot_failing_to_install_leaves_every_link_alone(tmp_path: Path) -> None:
    installer = FakeInstaller()
    first, second = make_bot(tmp_path, "alpha"), make_bot(tmp_path, "beta")
    olds = [seed_old_release(bot, installer) for bot in (first, second)]
    blocker = second.state_dir / "releases" / release_dir_name(NEW)
    blocker.mkdir()
    (blocker / "COMMIT").write_text(OTHER, encoding="utf-8")
    launcher = FakeLauncher(installer)
    wheel, constraints = wheel_files(tmp_path)

    with pytest.raises(AgentError):
        switcher(installer, launcher, io.StringIO()).switch([first, second], NEW[:12], wheel, constraints)

    assert [(b.state_dir / "current").resolve() for b in (first, second)] == [o.resolve() for o in olds]
    assert launcher.labels == []


def test_a_failed_bot_stops_the_rest(tmp_path: Path) -> None:
    installer = FakeInstaller()
    first, second = make_bot(tmp_path, "alpha"), make_bot(tmp_path, "beta")
    for bot in (first, second):
        seed_old_release(bot, installer)
    launcher = FakeLauncher(installer, boot_head=OLD)
    launcher.register(first)
    launcher.register(second)
    wheel, constraints = wheel_files(tmp_path)
    out = io.StringIO()

    assert switcher(installer, launcher, out).switch([first, second], NEW[:12], wheel, constraints) is False

    assert not any(label.startswith("local.beta") for label in launcher.labels)
    assert "beta" in out.getvalue()
    assert (second.state_dir / "current").resolve().name == release_dir_name(OLD)


def test_rollback_repoints_to_the_older_directory_without_installing(tmp_path: Path) -> None:
    installer = FakeInstaller()
    bot = make_bot(tmp_path)
    old = seed_old_release(bot, installer)
    launcher = FakeLauncher(installer)
    launcher.register(bot)
    wheel, constraints = wheel_files(tmp_path)
    sw = switcher(installer, launcher, io.StringIO())
    assert sw.switch([bot], NEW[:12], wheel, constraints) is True
    installs_before = list(installer.installs)

    assert sw.rollback([bot], release_dir_name(OLD)) is True

    assert (bot.state_dir / "current").resolve() == old.resolve()
    assert installer.installs == installs_before
    assert json.loads((bot.state_dir / "ingress.boot.json").read_text())["head"] == OLD


def test_rollback_fails_when_the_process_did_not_boot_the_older_commit(tmp_path: Path) -> None:
    installer = FakeInstaller()
    bot = make_bot(tmp_path)
    seed_old_release(bot, installer)
    launcher = FakeLauncher(installer)
    launcher.register(bot)
    wheel, constraints = wheel_files(tmp_path)
    assert switcher(installer, launcher, io.StringIO()).switch([bot], NEW[:12], wheel, constraints) is True
    stale = FakeLauncher(installer, boot_head=NEW)
    stale.register(bot)

    assert switcher(installer, stale, io.StringIO()).rollback([bot], release_dir_name(OLD)) is False


def test_rollback_to_a_directory_that_does_not_exist_changes_nothing(tmp_path: Path) -> None:
    installer = FakeInstaller()
    bot = make_bot(tmp_path)
    old = seed_old_release(bot, installer)
    launcher = FakeLauncher(installer)

    with pytest.raises(AgentError, match="그런 릴리스 디렉터리가 없다"):
        switcher(installer, launcher, io.StringIO()).rollback([bot], "0.1.0+gdeadbeef0000")

    assert (bot.state_dir / "current").resolve() == old.resolve()
    assert launcher.labels == []


def test_an_existing_release_directory_is_reused_not_reinstalled(tmp_path: Path) -> None:
    installer = FakeInstaller()
    bot = make_bot(tmp_path)
    seed_old_release(bot, installer)
    launcher = FakeLauncher(installer)
    launcher.register(bot)
    wheel, constraints = wheel_files(tmp_path)
    sw = switcher(installer, launcher, io.StringIO())
    assert sw.switch([bot], NEW[:12], wheel, constraints) is True
    count = len(installer.installs)

    assert sw.switch([bot], NEW[:12], wheel, constraints) is True
    assert len(installer.installs) == count


def test_a_current_that_is_a_real_directory_is_never_replaced(tmp_path: Path) -> None:
    installer = FakeInstaller()
    bot = make_bot(tmp_path)
    (bot.state_dir / "current").mkdir()
    launcher = FakeLauncher(installer)
    wheel, constraints = wheel_files(tmp_path)

    with pytest.raises(AgentError, match="심링크가 아니다"):
        switcher(installer, launcher, io.StringIO()).switch([bot], NEW[:12], wheel, constraints)

    assert (bot.state_dir / "current").is_dir() and not (bot.state_dir / "current").is_symlink()


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        (NEW, NEW),
        (NEW[:12], NEW[:12]),
        (f"build-{NEW[:12]}", NEW[:12]),
        (NEW[:12].upper(), NEW[:12]),
    ],
)
def test_resolve_commit_prefix_accepts_commit_or_tag(spec: str, expected: str) -> None:
    assert resolve_commit_prefix(spec) == expected


@pytest.mark.parametrize("spec", ["", "main", "abc123", "build-xyz", "g" * 12])
def test_resolve_commit_prefix_rejects_anything_that_cannot_identify_a_commit(spec: str) -> None:
    with pytest.raises(AgentError):
        resolve_commit_prefix(spec)


def test_pick_assets_finds_wheel_and_constraints_whatever_github_renamed_them_to() -> None:
    api = {
        "assets": [
            {"name": "constraints.txt", "browser_download_url": "https://example.test/c"},
            {"name": "slack_cli_agent-0.1.0.gbbbbbbbbbbbb-py3-none-any.whl", "browser_download_url": "https://example.test/w"},
        ]
    }
    assert pick_assets(api) == (
        "slack_cli_agent-0.1.0.gbbbbbbbbbbbb-py3-none-any.whl",
        "https://example.test/w",
        "https://example.test/c",
    )


def test_pick_assets_rejects_a_release_missing_either_asset() -> None:
    with pytest.raises(AgentError, match="자산"):
        pick_assets({"assets": [{"name": "constraints.txt", "browser_download_url": "u"}]})


def serve_release(monkeypatch: pytest.MonkeyPatch, wheel_name: str) -> None:
    meta = {
        "assets": [
            {"name": "constraints.txt", "browser_download_url": "https://example.test/c"},
            {"name": wheel_name, "browser_download_url": f"https://example.test/{wheel_name.replace('+', '%2B')}"},
        ]
    }

    def urlopen(request: urllib.request.Request, timeout: int) -> io.BytesIO:
        is_api = request.full_url.startswith("https://api.github.com/")
        return io.BytesIO(json.dumps(meta).encode() if is_api else b"data")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)


def test_fetch_release_saves_the_wheel_under_the_asset_name_not_the_encoded_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "slack_cli_agent-0.1.0+gbbbbbbbbbbbb-py3-none-any.whl"
    serve_release(monkeypatch, name)

    wheel, _ = fetch_release("owner/repo", NEW, tmp_path)

    assert wheel == tmp_path / name
    assert wheel.read_bytes() == b"data"


@pytest.mark.parametrize("name", ["../escape.whl", "sub\\escape.whl"])
def test_fetch_release_rejects_an_asset_name_with_a_path_separator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    serve_release(monkeypatch, name)
    dest = tmp_path / "dest"

    with pytest.raises(AgentError, match="경로 구분자"):
        fetch_release("owner/repo", NEW, dest)

    assert not (tmp_path / "escape.whl").exists()
    assert not dest.exists()


def test_discover_targets_keeps_only_bots_whose_services_launchd_has_loaded(tmp_path: Path) -> None:
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    for name in ("alpha", "beta"):
        state = tmp_path / f".{name}"
        state.mkdir()
        (profiles / f"{name}.json").write_text(
            json.dumps(
                {
                    "name": name,
                    "primary_engine": {"type": "claude", "binary": "python3", "model": "m"},
                    "owner_user_id": "U1",
                    "troubleshoot_channel": "C1",
                    "state_dir": str(state),
                }
            ),
            encoding="utf-8",
        )
    loaded = {"local.alpha.worker", "local.alpha.ingress", "local.alpha.supervisor"}

    found = discover_targets([profiles], names=None, loaded_labels=lambda: loaded)

    assert [bot.name for bot in found] == ["alpha"]
    assert found[0].roles == ("worker", "ingress")
    named = discover_targets([profiles], names=["beta"], loaded_labels=lambda: loaded)
    assert [bot.name for bot in named] == ["beta"]


def test_cli_rollback_and_to_cannot_be_combined() -> None:
    with pytest.raises(SystemExit):
        SlackCliAgent().run(["release", "--to", NEW, "--rollback", "x", "--profile", "alpha"])


def test_cli_requires_a_bot_selection(capsys: pytest.CaptureFixture[str]) -> None:
    out = io.StringIO()
    assert SlackCliAgent().run(["release", "--to", NEW], stdout=out) == 2
    assert "--profile" in out.getvalue() and "--all" in out.getvalue()


def test_a_refused_restart_request_fails_the_switch(tmp_path: Path) -> None:
    installer = FakeInstaller()
    bot = make_bot(tmp_path)
    seed_old_release(bot, installer)
    launcher = FakeLauncher(installer, refuse=frozenset({"local.alpha.worker"}))
    launcher.register(bot)
    wheel, constraints = wheel_files(tmp_path)
    out = io.StringIO()

    assert switcher(installer, launcher, out).switch([bot], NEW[:12], wheel, constraints) is False
    assert "재기동 요청이 거부됐다" in out.getvalue()
