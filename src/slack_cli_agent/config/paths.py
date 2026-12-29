"""Paths under the state directory, assembled in one place."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

PROFILE_DIR_ENV = "SLACK_CLI_AGENT_PROFILE_DIR"
_APP_DIR_NAME = "slack-cli-agent"


def _env_dirs(env: Mapping[str, str]) -> tuple[Path, ...]:
    raw = env.get(PROFILE_DIR_ENV, "")
    return tuple(Path(part).expanduser() for part in raw.split(os.pathsep) if part)


def user_profile_dir(env: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    """Where an installed bot keeps its profiles.

    XDG says a relative XDG_CONFIG_HOME must be ignored, so it falls back to
    ~/.config in that case. The `profiles/` leaf matches the layout the repo
    already uses for profile files.
    """
    env = os.environ if env is None else env
    home = home or Path.home()
    configured = Path(env.get("XDG_CONFIG_HOME", "")).expanduser()
    base = configured if configured.is_absolute() else home / ".config"
    return base / _APP_DIR_NAME / "profiles"


def default_profile_dirs(
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    cwd: Path | None = None,
) -> tuple[Path, ...]:
    """Search order used by every command that takes --profile-dir.

    The environment wins so one machine can run several bots, the user config
    directory is what an installed bot uses, and the current directory stays
    last so running from a checkout keeps working.
    """
    env = os.environ if env is None else env
    ordered = (*_env_dirs(env), user_profile_dir(env, home), cwd or Path.cwd())
    seen: list[Path] = []
    for path in ordered:
        if path not in seen:
            seen.append(path)
    return tuple(seen)


def default_profile_write_dir(
    env: Mapping[str, str] | None = None, home: Path | None = None
) -> Path:
    """Where `init` puts a new profile: the first place the search will look."""
    env = os.environ if env is None else env
    configured = _env_dirs(env)
    return configured[0] if configured else user_profile_dir(env, home)


def claude_project_slug(workdir: Path | str) -> str:
    """The directory name Claude Code derives from a work directory.

    Every character other than an ASCII letter or digit becomes `-`. Session
    transcripts and the memory directory sit under
    `<home>/.claude/projects/<this slug>`.
    """
    return re.sub(r"[^A-Za-z0-9]", "-", str(workdir))


@dataclass(frozen=True)
class StatePaths:
    root: Path

    @classmethod
    def for_bot(cls, name: str, home: Path | None = None) -> StatePaths:
        return cls((home or Path.home()) / f".{name}")

    @property
    def credentials(self) -> Path:
        """Slack tokens. Operator-owned, never part of the installed package."""
        return self.root / "credentials.json"

    @property
    def channels(self) -> Path:
        return self.root / "channels.json"

    @property
    def prompts(self) -> Path:
        return self.root / "prompts"

    @property
    def agents(self) -> Path:
        """Per-bot wording of the core default workers, read before the package copy."""
        return self.root / "agents"

    @property
    def persona(self) -> Path:
        return self.root / "persona"

    @property
    def watch_out(self) -> Path:
        """Background watch results. Under the bot rather than the work
        directory, so a channel pointed at a real repository does not get a
        .watch-out/ inside it."""
        return self.root / "watch-out"

    @property
    def format_originals(self) -> Path:
        """Pre-edit message bodies, saved before a format-fix rewrite overwrites
        them. Lets a wrong rewrite be compared against what the message said,
        which chat.update otherwise erases."""
        return self.root / "format_originals"

    @property
    def responses(self) -> Path:
        """Bot replies, logged per channel into per-day files."""
        return self.root / "responses"

    @property
    def proposals(self) -> Path:
        """Learning proposal files, one set per day."""
        return self.root / "proposals"

    @property
    def knowledge(self) -> Path:
        """Per-channel knowledge files a human writes and edits."""
        return self.persona / "knowledge"

    @property
    def learned(self) -> Path:
        """Where the learning batch appends. Separate from `knowledge` because a
        human editing a file and a batch appending to it clobber each other, and
        because a machine-written line carries less weight than a written one.
        File names match `knowledge`: `_*.md` common, `<channel>.md` per
        channel.
        """
        return self.persona / "learned"

    @property
    def local(self) -> Path:
        """Per-bot channel rules the knowledge mirror must not touch. The mirror
        copies a sibling bot's `knowledge/` and `prompts/` over this bot's every
        night, so a rule meant for one bot only lives here and loads last, over
        everything the mirror could have replaced. Only `<channel>.md`.
        """
        return self.persona / "local"

    @property
    def memory(self) -> Path:
        """Facts the bot keeps across sessions, one file each plus `MEMORY.md`.

        Claude Code puts its memory under
        `<home>/.claude/projects/<slugified workdir>/memory`, which is per work
        directory and unwritable in dontAsk mode (a `.claude` component). A
        bot's memory is one set per bot, so it lives here and every work
        directory's engine-side path is a symlink to it (engine/claude.py
        prepare()). Writes go to this path; the prompt names it
        (prompt/sections.MemoryPathSection).
        """
        return self.root / "memory"

    @property
    def memory_index(self) -> Path:
        """The index Claude Code loads each session. One line per memory file."""
        return self.memory / "MEMORY.md"

    @property
    def private(self) -> Path:
        """Records about the owner's own person and family.

        The memory index loads every session regardless of who spoke, so a line
        there reaches a non-owner turn as well. These files sit outside
        `memory` and off the index; the path is named only in the owner-only
        MemoryPathSection, so a non-owner turn sees neither path nor content.
        """
        return self.root / "private"

    @property
    def wiki(self) -> Path:
        """Topic pages of domain facts. Only `index.md` is sent every turn; the
        model opens a page itself when the topic matches."""
        return self.persona / "wiki"

    @property
    def skills(self) -> Path:
        """Bot-owned skill files, kept out of any engine's shared home directory.

        Layout expected inside varies by engine (see engine/claude.py,
        engine/codex.py, engine/gemini.py for what each one can actually see).
        """
        return self.root / "skills"

    @property
    def skill_files(self) -> Path:
        """Where a skill's own files live, and the only place the bot can write them.

        Claude Code refuses Write/Bash on any path holding a `.claude`
        component while in dontAsk mode, even when its parent came in through
        --add-dir. Its skill discovery path is exactly such a
        path, so the two are split: this directory holds the files, and the
        engine points the discovery path here (engine/claude.py prepare()).
        """
        return self.skills / "installed"

    @property
    def tmp(self) -> Path:
        """Bot-only tmp, handed to engine children as TMPDIR/CLAUDE_CODE_TMPDIR.
        Pruned daily (engine/environment.prune_bot_tmp)."""
        return self.root / "tmp"

    @property
    def engine_dir(self) -> Path:
        return self.root / "engine"

    @property
    def engine_state(self) -> Path:
        return self.root / "engine_state.json"

    @property
    def claude_account_state(self) -> Path:
        return self.root / "claude_account_state.json"

    @property
    def database(self) -> Path:
        """All machine state: queue, sessions, audit trail, postmortems, watch queue."""
        return self.root / "state.db"

    @property
    def steering(self) -> Path:
        """Per-job inboxes of messages that reached a running turn (guard/steering)."""
        return self.root / "steer"

    @property
    def upload_outbox(self) -> Path:
        """Per-turn directories an isolated engine leaves files in for the bot to post."""
        return self.root / "upload-outbox"

    @property
    def unregistered_channels(self) -> Path:
        """When the owner was last called in each unregistered channel."""
        return self.root / "unregistered_channels.json"

    @property
    def audit_log(self) -> Path:
        """Audit log copy, kept alongside the DB since external tools read this format."""
        return self.root / "audit.jsonl"

    @property
    def state_snapshot(self) -> Path:
        """Process state snapshot, rewritten wholesale on a timer."""
        return self.root / "state.json"

    def engine_settings(self, engine_type: str) -> Path:
        return self.engine_dir / f"settings-{engine_type}.json"

    @property
    def apply_requests(self) -> tuple[Path, Path]:
        """Restart request marker a turn leaves, and the name a supervisor
        renames it to once it has picked it up (reliability/restart.py)."""
        return (self.root / "apply-request", self.root / "apply-running")

    @property
    def worker_wake(self) -> Path:
        """Unix socket ingress notifies and the worker waits on (core/wake.py)."""
        return self.root / "worker.wake"

    def pid_file(self, role: str) -> Path:
        """PID of a running service process, one file per role.

        Ingress and worker run as separate processes, so each records its own
        `<role>.pid` to avoid one overwriting the other (reliability/pidfile.py).
        """
        return self.root / f"{role}.pid"

    def boot_record(self, role: str) -> Path:
        """What a process recorded at start: its PID and the code it loaded
        (reliability/bootrecord.py)."""
        return self.root / f"{role}.boot.json"

    @property
    def deploy_target(self) -> Path:
        """Commit the deploy script meant to put into service.

        A restart only compares the install checkout with what the new process
        loaded, so a checkout left behind matches itself and reports success.
        This file is the outside reference that catches that
        (reliability/deploytarget.py).
        """
        return self.root / "deploy-target.json"

    @property
    def post_deploy_canary(self) -> Path:
        """Last commit the supervisor ran its post-deploy request for (reliability/canary.py)."""
        return self.root / "post-deploy-canary.json"

    @property
    def ack_claims(self) -> Path:
        """One claim file per request that picks the poster of its first ack (core/ack_claims)."""
        return self.root / "ack-claims"

    @property
    def progress(self) -> Path:
        """One log per in-flight request, written by the engine's own tool hook.

        Kept out of engine_dir: that directory is an engine's home, and a
        file appearing inside it is read by the CLI as configuration.
        """
        return self.root / "progress"

    def ensure(self) -> None:
        for path in (self.root, self.prompts, self.persona, self.engine_dir,
                     self.progress, self.skill_files, self.memory):
            path.mkdir(parents=True, exist_ok=True)
