"""Channel settings, kept as a file so people can edit them and have the change apply without a restart."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from ..core.channel_kind import is_direct_message_channel
from ..core.errors import ConfigError
from ..storage.atomic_file import write_text_atomic

log = logging.getLogger(__name__)

#: Rendering and progress defaults, named once because the dataclass field and
#: from_dict() both need them.
DEFAULT_RICH = True
DEFAULT_PROGRESS = True
DEFAULT_PROGRESS_CARD = True

DM_SLUG = "dm"

#: Called with the old and the new slug when a channel's slug moves. Only an
#: explicit False means "still under the old slug, come back to it" -- a
#: callback that returns nothing is taken as done.
SlugChange = Callable[[str, str], bool | None]

SLUG_RETRY_INTERVAL_SEC = 60.0
"""How long to wait before retrying a move the callback reported as failed.

An attempt cap would turn a long outage into a permanent miss, so the retry
never stops -- only its rate is bounded. Without a bound every
get/is_registered/all pays the migrator's lock timeout again. A move whose
target slug is different from the one that failed is a new event and is
attempted at once.
"""

SLUG_RETRY_MARKER_SUFFIX = ".slug-retry"
"""Marker file holding the next retry deadline, kept beside the channel file.

It is a wall-clock epoch because monotonic clocks are not comparable between
processes.
"""


def _now() -> float:
    """Wall clock, named so the retry deadline can be moved in tests without
    patching the time module for everything else."""
    return time.time()


KNOWN_KEYS = frozenset(
    {
        "name", "mode", "workdir", "model", "effort", "persona", "knowledge",
        "trusted_users", "answer_unaddressed", "answer_top_level", "flat_reply", "broadcast_reply",
        "session_scope",
        "disclose_mechanism", "full_authority", "operator_full", "skills",
        "light_context", "rich", "chat",
        "progress", "progress_card", "bot_mentions", "code_first", "peer_turn_limit", "stats_footer", "model_footer",
        "intake_ack", "reply_ratio",
        "user_tools", "tool_enforcement",
        "operators", "operator_bots", "airflow_admins", "extra_tools",
        "observe_only", "allowed_senders", "event_log", "trusted_delegate_bots", "mid_turn_steering",
        "profile_edit_bots",
    }
)
"""Channel-setting keys the core reads. Org-specific keys (like org_admins)
aren't here — plugins read those from `extra`.
"""

EXTRA_READ_KEYS = frozenset({"advisor", "shadow_judge"})
"""Keys the core reads from `extra` rather than from a field."""

#: How hard an engine must enforce this channel's tool list. `audited` lets an
#: engine that can't hold an exact allowlist run anyway with the downgrade
#: recorded; `strict` refuses instead.
TOOL_ENFORCEMENT_AUDITED = "audited"
TOOL_ENFORCEMENT_STRICT = "strict"
TOOL_ENFORCEMENT_LEVELS = (TOOL_ENFORCEMENT_AUDITED, TOOL_ENFORCEMENT_STRICT)

CHAT_DEFAULT = "normal"
"""Default chat volume, used when assembling prompts."""


@dataclass(frozen=True)
class ChannelConfig:
    channel_id: str
    name: str = ""
    """Channel name from Slack, for display. Falls back to the channel ID
    on lookup failure, filled in at read time so it's never blank."""
    mode: str = "default"
    workdir: Path | None = None
    model: str = ""
    effort: str = ""
    persona: str = ""
    #: Another channel's slug, so a pair that must know the same things
    #: shares one knowledge file. Used by `channel_slug` below.
    knowledge: str = ""
    trusted_users: frozenset[str] = frozenset()
    user_tools: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    """Per-user extra tools. The org-specific value (an ops script, say) lives
    in the channel file, not in the installed package."""
    answer_unaddressed: bool = True
    """Answers a mention-less *thread reply* in this channel. On by default: a
    thread the bot already speaks in reads as a conversation. A channel that
    must answer only when named sets it to false explicitly.
    `answer_top_level` is the separate key for top-level messages."""
    trusted_delegate_bots: frozenset[str] = frozenset()
    """User IDs (U...) or bot IDs (B...) of bots whose mention here skips the
    peer cap and runs as a delegated turn. Merged with the profile's list; a
    malformed value reads as nobody."""
    profile_edit_bots: frozenset[str] = frozenset()
    """User IDs or bot IDs whose delegated turn here may run the profile command.
    Being in trusted_delegate_bots alone does not grant it; a malformed value
    reads as nobody."""
    peer_turn_limit: int | None = None
    reply_ratio: float = 1.0
    """Share of unaddressed messages this channel answers, 0 to 1. 1 answers
    every one the other checks let through; 0.5 answers about half. The
    owner's own posts, a reply to the bot's question and an attachment are
    not sampled."""
    """Bot-to-bot exchange cap for this channel's threads. None keeps the
    process default, 0 turns the cap off."""
    answer_top_level: bool = True
    """Answers a mention-less *top-level* message (not a thread reply) in this
    channel. On by default, so every bot answers
    without a mention. `answer_unaddressed` only releases thread replies. A
    team channel where people talk to each other sets this to false so the
    bot doesn't butt in -- a separate key from `answer_unaddressed` for
    exactly that reason."""
    model_footer: bool = True
    """Ends a rich reply with the short model line. False drops it, and
    stats_footer is ignored too, since that footer also names the model."""
    stats_footer: bool = False
    """Ends each reply with elapsed time, model, effort, token count and cache
    hit rate instead of the short elapsed/model line."""
    intake_ack: bool = True
    """Channel-level off for the intake ack (RuntimeSettings.intake_ack is the
    process switch). Only matters when that switch is on."""
    broadcast_reply: bool = False
    """Replies in the thread and also sends the answer to the channel
    (reply_broadcast). Ignored when flat_reply is on, since that posts no
    thread reply at all."""
    flat_reply: bool = False
    """Posts the answer to a top-level message straight to the channel instead
    of opening a thread off it. Off by default (answers are threaded); a
    channel opts in by setting it to true. A message that is
    itself a thread reply is still answered in that thread (see
    `reply_is_flat`), so conversations already in a thread stay there."""
    session_scope: str = "thread"
    mid_turn_steering: bool = True
    """Lets the owner's and trusted delegate bots' messages that arrive while a turn
    runs reach it at its next tool call. Off keeps them for the next turn."""
    disclose_mechanism: bool = False
    full_authority: bool = False
    """Grants the owner full authority in this channel as if it were their own
    DM -- mechanism disclosure, usage figures, self-configuration. Off by
    default, so a normal channel still confines full authority to the DM. A
    channel the owner treats as their own console turns it on. `disclose_mechanism`
    is the narrower flag (explanations only); this is the DM-equivalent."""
    operator_full: bool = False
    """Lets a non-owner this channel names in `user_tools` actually use a
    write-capable tool it granted by its bare name (`Bash`, `Edit`, `Write`,
    `NotebookEdit`). Off by default, so naming one of those tools for someone
    in an ordinary channel still does nothing -- AccessPolicy.channel_tools_for
    drops it before it reaches the engine's tool list. Both axes key off this
    one flag: it also tells engine/claude.py's settings overlay not to deny
    the tool once the name axis let it through, so naming a tool and actually
    getting it never disagree. Scoped grants like `Bash(ops_ctl.sh:*)` are
    unaffected either way -- only the bare tool name needs this flag."""
    operators: frozenset[str] = frozenset()
    """Users who may make this bot act here. A non-owner listed here, or anyone
    when it holds ``"*"``, gets the profile's operator_tools minus the bare
    write tools (``operator_full`` returns those). A bot never counts here; see
    ``operator_bots``."""
    operator_bots: frozenset[str] = frozenset()
    """Bot accounts that act here as operators, named one by one ("*" is not
    honored for bots). Standing, unlike the delegation ledger, so it is meant
    for an owner-only channel."""
    airflow_admins: frozenset[str] = frozenset()
    """Users who get the profile's airflow_ctl wrapper as a scoped Bash grant."""
    extra_tools: tuple[str, ...] = ()
    """Tools every turn in this channel gets, owner included. A bare write tool
    still needs ``operator_full`` for a non-owner."""
    skills: bool = False
    light_context: bool = False
    rich: bool = DEFAULT_RICH
    """Markdown blocks are the default rendering. A channel that needs plain
    text turns it off."""
    chat: str = CHAT_DEFAULT
    tool_enforcement: str = TOOL_ENFORCEMENT_AUDITED
    progress: bool = DEFAULT_PROGRESS
    """Whether to show progress for long-running work. A channel that wants a
    quiet thread turns it off."""
    progress_card: bool = DEFAULT_PROGRESS_CARD
    """Whether progress posts the step card. The card appears only once there is
    a real step. Turning it off keeps the log hook."""
    bot_mentions: bool = False
    """Whether this bot may call another bot by mention. Off by default: a
    mention another bot posts wakes this one, so two bots naming each other
    keep each other awake. A channel where bots hand work to each other turns
    it on; BotMentionGuard still strips the mention of whoever asked, which is
    the leg that closes the loop."""
    code_first: bool = False
    """Whether an answer leaning on documents must first look at the code and
    cite the code host. Off by default: only a channel whose questions are
    about current behaviour (where a tracker can lag the code) wants it. The
    deployment turns the set of code-first channels into the
    CODE_FIRST_CHANNELS env the Stop hook reads."""
    observe_only: bool = False
    """The bot never answers here and takes no Slack action. Only posts from
    `allowed_senders` (and the owner) are appended to the event log. Read as
    truthy, so a mistyped value stays silent rather than answering."""
    allowed_senders: frozenset[str] = frozenset()
    """User IDs (U...) or bot IDs (B...) whose posts are logged in an
    observe-only channel. A malformed value reads as nobody, leaving the owner."""
    event_log: str = ""
    """JSONL path for the observe-only log. Empty uses the default under the
    agent-share bus directory."""
    extra: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, channel_id: str, data: Mapping[str, Any]) -> ChannelConfig:
        """Refuses a value it can't read. For the write path and preflight,
        where a bad value must not be persisted or pass a boot check."""
        config, rejected = cls.lenient_from_dict(channel_id, data)
        if rejected:
            raise ConfigError(" / ".join(rejected))
        return config

    @classmethod
    def lenient_from_dict(
        cls, channel_id: str, data: Mapping[str, Any]
    ) -> tuple[ChannelConfig, tuple[str, ...]]:
        """Never raises; each unreadable value falls back to the safest one.

        For the read path, which parses every channel on every request. Failing
        the whole file there means one channel's typo stops requests in channels
        that have nothing to do with it. The fallback is the strict
        side, not the permissive default, so a typo can't quietly drop
        enforcement.
        """
        workdir = data.get("workdir")
        enforcement, rejected = cls._tool_enforcement(channel_id, data)
        return cls(
            channel_id=channel_id,
            name=str(data.get("name") or channel_id),
            mode=str(data.get("mode", "default")),
            workdir=Path(str(workdir)).expanduser() if workdir else None,
            model=str(data.get("model", "")),
            effort=str(data.get("effort", "")),
            persona=str(data.get("persona", "")),
            knowledge=_first_alias(data.get("knowledge")),
            trusted_users=frozenset(data.get("trusted_users") or ()),
            user_tools={
                str(user): tuple(str(tool) for tool in (tools or ()))
                for user, tools in (data.get("user_tools") or {}).items()
            },
            answer_unaddressed=data.get("answer_unaddressed") is None or bool(data["answer_unaddressed"]),
            answer_top_level=data.get("answer_top_level") is None or bool(data["answer_top_level"]),
            peer_turn_limit=_peer_turn_limit(data.get("peer_turn_limit")),
            reply_ratio=_reply_ratio(data.get("reply_ratio")),
            stats_footer=bool(data.get("stats_footer", False)),
            model_footer=bool(data.get("model_footer", True)),
            intake_ack=bool(data.get("intake_ack", True)),
            flat_reply=bool(data.get("flat_reply", False)),
            broadcast_reply=bool(data.get("broadcast_reply", False)),
            session_scope=str(data.get("session_scope") or "thread"),
            mid_turn_steering=bool(data.get("mid_turn_steering", True)),
            disclose_mechanism=bool(data.get("disclose_mechanism", False)),
            full_authority=bool(data.get("full_authority", False)),
            operator_full=bool(data.get("operator_full", False)),
            operators=_id_set(data.get("operators")),
            operator_bots=_id_set(data.get("operator_bots")),
            airflow_admins=_id_set(data.get("airflow_admins")),
            extra_tools=_tool_names(data.get("extra_tools")),
            skills=bool(data.get("skills", False)),
            light_context=bool(data.get("light_context", False)),
            rich=bool(data.get("rich", DEFAULT_RICH)),
            chat=str(data.get("chat") or CHAT_DEFAULT),
            tool_enforcement=enforcement,
            progress=bool(data.get("progress", DEFAULT_PROGRESS)),
            progress_card=bool(data.get("progress_card", DEFAULT_PROGRESS_CARD)),
            bot_mentions=bool(data.get("bot_mentions", False)),
            code_first=bool(data.get("code_first", False)),
            observe_only=bool(data.get("observe_only", False)),
            allowed_senders=_id_set(data.get("allowed_senders")),
            trusted_delegate_bots=_id_set(data.get("trusted_delegate_bots")),
            profile_edit_bots=_id_set(data.get("profile_edit_bots")),
            event_log=str(data.get("event_log") or ""),
            extra={k: v for k, v in data.items() if k not in KNOWN_KEYS},
        ), rejected

    @staticmethod
    def _tool_enforcement(channel_id: str, data: Mapping[str, Any]) -> tuple[str, tuple[str, ...]]:
        """An unknown value never reads as the permissive default. A typo in
        `strict` would otherwise drop enforcement without a word."""
        if "tool_enforcement" not in data:
            return TOOL_ENFORCEMENT_AUDITED, ()
        level = data["tool_enforcement"]
        if not isinstance(level, str) or level not in TOOL_ENFORCEMENT_LEVELS:
            known = ", ".join(TOOL_ENFORCEMENT_LEVELS)
            return TOOL_ENFORCEMENT_STRICT, (
                f"채널 {channel_id} 의 tool_enforcement 값이 잘못됐다 : {level} (가능한 값: {known})",
            )
        return level, ()


class HasRich(Protocol):
    """Anything carrying the rendering flag. watchrunner declares its own
    narrow protocol rather than importing the whole config type."""

    @property
    def rich(self) -> bool: ...


def reply_is_flat(config: object | None, ts: str, thread_ts: str) -> bool:
    """Whether an answer posts at channel top level instead of in a thread.

    flat_reply applies only to a top-level trigger (no thread, or the thread
    root itself). A reply inside a thread is answered in that thread even on a
    flat channel; posting it at top level would cut it off from the
    conversation it belongs to. An empty `ts` is a caller that cannot tell
    (a held report, a follow-up), which keeps the channel setting as is.
    """
    if not getattr(config, "flat_reply", False):
        return False
    return not ts or not thread_ts or ts == thread_ts


def channel_is_rich(config: HasRich | None) -> bool:
    """Rendering mode for a channel that may not be registered. A bot answers a
    mention anywhere, so `config is None` means "not in channels.json", not
    "plain text"."""
    return ChannelConfig(channel_id="").rich if config is None else config.rich


def advisor_enabled(config: ChannelConfig | None) -> bool:
    """Whether the channel allows the advisor structure.

    On unless the channel's ``extra`` carries ``"advisor": false``; an
    unregistered channel and a channel without the key are on. The older
    ``{"executor": "<model>"}`` dict is on too (see advisor_executor). The
    engine's own advisor setting is a second, separate condition.
    """
    return config is None or config.extra.get("advisor") is not False


def advisor_executor(config: ChannelConfig | None) -> str:
    """The executor model a channel's ``advisor`` dict names, "" when none."""
    if config is None:
        return ""
    block = config.extra.get("advisor")
    if not isinstance(block, Mapping):
        return ""
    return str(block.get("executor") or "")


def is_trusted_delegate(
    profile_ids: frozenset[str], config: ChannelConfig | None, user: str, bot_id: str,
) -> bool:
    """Whether the sender is listed (profile or channel) by user ID or bot ID."""
    listed = profile_ids | (config.trusted_delegate_bots if config else frozenset())
    return bool(listed) and ((bool(user) and user in listed) or (bool(bot_id) and bot_id in listed))


def trusted_delegate_checker(
    profile_ids: frozenset[str], get: Callable[[str], ChannelConfig | None],
) -> Callable[[str, str, str], bool]:
    """(channel, user, bot_id) -> whether the sender is a trusted delegate there."""
    return lambda channel, user, bot_id: is_trusted_delegate(profile_ids, get(channel), user, bot_id)


def _id_set(raw: Any) -> frozenset[str]:
    """A list of user IDs; anything that isn't a list reads as nobody."""
    if not isinstance(raw, (list, tuple)):
        return frozenset()
    return frozenset(str(u) for u in raw if str(u).strip())


def _tool_names(raw: Any) -> tuple[str, ...]:
    """A list of tool names; non-strings and blanks are dropped, and a non-list
    reads as none."""
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(t.strip() for t in raw if isinstance(t, str) and t.strip())


def airflow_admins(config: ChannelConfig | None) -> frozenset[str]:
    """Slack user IDs the channel lists under ``airflow_admins``.
    Unlisted channels give nobody the Airflow role."""
    if config is None:
        return frozenset()
    return config.airflow_admins


def is_channel_operator(config: ChannelConfig | None, user: str, *, is_bot: bool = False) -> bool:
    """True when the channel's ``operators`` list names the user or
    holds ``"*"``. A bot is never an operator: letting a bot's mention open the
    operator path erases the permission boundary."""
    if config is None or not user:
        return False
    if is_bot:
        # Only a bot the channel names in operator_bots; "*" never covers bots.
        return user in config.operator_bots
    # A controller bot reaches here with is_bot=False (TurnBasisResolver._restricted_bot
    # treats it like a person), so a channel that names it only under
    # operator_bots must still count it.
    return "*" in config.operators or user in config.operators or user in config.operator_bots


class ChannelRegistry:
    """Re-reads the channel-config file on every access, but only reparses
    when mtime changes, so hand-edits apply without a restart."""

    def __init__(
        self, path: Path, *, on_slug_change: SlugChange | None = None
    ) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._mtime: float = -1.0
        self._configs: dict[str, ChannelConfig] = {}
        self._on_slug_change = on_slug_change
        #: Slug per channel as of the last parse. Empty before the first one,
        #: which makes every registered channel read as "was the channel ID".
        self._slugs: dict[str, str] = {}
        #: Moves the callback refused, per channel. Read to tell a retry from
        #: a slug that moved again, which must not wait for the interval.
        self._slug_retry_pending: dict[str, tuple[str, str]] = {}
        #: Fallback deadline for when the marker file cannot be written.
        self._slug_retry_at: float | None = None
        self._slug_retry_marker = path.with_name(path.name + SLUG_RETRY_MARKER_SUFFIX)

    def get(self, channel_id: str) -> ChannelConfig | None:
        return self._current().get(channel_id)

    def is_registered(self, channel_id: str) -> bool:
        return channel_id in self._current()

    def all(self) -> dict[str, ChannelConfig]:
        return dict(self._current())

    def channel_ids(self) -> list[str]:
        return list(self._current())

    def answerable_ids(self) -> list[str]:
        """Channels the bot may answer in. Observe-only ones are left out so
        catch-up cannot turn a missed post there into a turn."""
        return [cid for cid, cfg in self._current().items() if not cfg.observe_only]

    def update(self, channel_id: str, changes: Mapping[str, Any]) -> ChannelConfig:
        """Merges changes into one channel's config, creating it if missing.
        Unknown keys are preserved since plugins may own them."""
        with self._lock:
            raw = self._read_raw()
            entry = dict(raw.get(channel_id) or {})
            entry.update(changes)
            raw[channel_id] = entry
            self._write_raw(raw)
            return self._configs[channel_id]

    def register(self, channel_id: str, name: str = "") -> bool:
        """Registers a channel the owner called the bot in. False means it was
        already registered, so nothing was written and no notice is due.

        The mode is `default`, not the original's `private`: an unregistered
        channel already answers under `default` here, and writing `private`
        would change how channels that work today are answered.
        """
        with self._lock:
            raw = self._read_raw()
            existing = raw.get(channel_id)
            if existing is not None:
                # A name left as the channel ID or empty by an earlier failed lookup is repaired
                # now that the real name arrived. Returns False so this is not re-announced as new.
                if name and name != channel_id and existing.get("name") in ("", channel_id):
                    entry = dict(existing)
                    entry["name"] = name
                    raw[channel_id] = entry
                    self._write_raw(raw)
                return False
            raw[channel_id] = {"name": name or channel_id, "mode": "default"}
            self._write_raw(raw)
            return True

    def remove(self, channel_id: str) -> bool:
        """Unregisters a channel. Returns False if it wasn't registered."""
        with self._lock:
            raw = self._read_raw()
            if channel_id not in raw:
                return False
            del raw[channel_id]
            self._write_raw(raw)
            return True

    def _read_raw(self) -> dict[str, Any]:
        """Reads the file as-is; unknown keys must survive, so this can't
        just parse straight into ChannelConfig.

        A file that exists but can't be read raises. The callers replace the
        whole file, so reading a broken one as empty would drop every other
        channel's settings on the next command. A missing file is
        different — that is the first registration.
        """
        if not self._path.exists():
            return {}
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConfigError(f"채널 설정을 읽지 못해 쓰기를 멈춘다 : {self._path} : {exc}") from exc
        if not isinstance(raw, Mapping):
            raise ConfigError(f"채널 설정의 최상위가 사전이 아니다 : {self._path}")
        return dict(raw)

    def _write_raw(self, raw: Mapping[str, Any]) -> None:
        """Writes to a temp file and replaces atomically, so a reader never
        sees a truncated write mid-edit — only the old file or the new one,
        never both.

        Updates the cache directly afterward: on filesystems with 1-second
        mtime resolution, two writes in the same second wouldn't otherwise
        be noticed.
        """
        configs = {
            cid: ChannelConfig.from_dict(cid, data)
            for cid, data in raw.items()
            if isinstance(data, Mapping)
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(self._path, json.dumps(raw, ensure_ascii=False, indent=2), mode=0o666)
        self._configs = configs
        try:
            self._mtime = self._path.stat().st_mtime
        except OSError:
            self._mtime = -1.0
        self._announce_slugs()

    def _current(self) -> dict[str, ChannelConfig]:
        with self._lock:
            try:
                mtime = self._path.stat().st_mtime
            except OSError:
                self._mtime, self._configs = -1.0, {}
                return self._configs
            if mtime != self._mtime:
                self._configs = self._parse()
                self._mtime = mtime
                self._announce_slugs()
            elif self._slug_retry_due():
                # The config is unchanged, so only the failed move is retried;
                # reparsing the file would read the same bytes again.
                self._announce_slugs()
            return self._configs

    def _slug_retry_due(self) -> bool:
        if not self._slug_retry_pending:
            return False
        deadline = self._read_retry_deadline()
        # An unreadable or missing marker reads as due: a failed move that
        # never retries is a permanent miss.
        return deadline is None or _now() >= deadline

    def _read_retry_deadline(self) -> float | None:
        try:
            text = self._slug_retry_marker.read_text(encoding="utf-8")
        except OSError:
            return self._slug_retry_at
        try:
            return float(text.strip())
        except ValueError:
            # A torn write from another process; the in-process deadline still
            # bounds the rate.
            return self._slug_retry_at

    def _write_retry_deadline(self, deadline: float | None) -> None:
        self._slug_retry_at = deadline
        if deadline is None:
            with suppress(OSError):
                self._slug_retry_marker.unlink()
            return
        try:
            self._slug_retry_marker.parent.mkdir(parents=True, exist_ok=True)
            self._slug_retry_marker.write_text(f"{deadline}", encoding="utf-8")
        except OSError as exc:
            log.warning(
                "이사 재시도 표식을 쓰지 못해 이 프로세스 안에서만 간격을 둔다 : %s : %s",
                self._slug_retry_marker, exc,
            )

    def _announce_slugs(self) -> None:
        """Reports every channel whose slug moved since the last parse.

        An unknown channel counts as having been unregistered, which is the
        channel ID for a channel and `dm` for a DM -- naming a DM by its ID
        here would report a move that never happened. Runs under the lock so
        the move it triggers cannot race a second reparse.
        """
        previous, self._slugs = self._slugs, {
            cid: channel_slug(cid, config) for cid, config in self._configs.items()
        }
        if self._on_slug_change is None:
            return
        moved = [
            (cid, previous.get(cid) or channel_slug(cid, None), new)
            for cid, new in self._slugs.items()
        ]
        moved.extend(
            (cid, old, channel_slug(cid, None))
            for cid, old in previous.items()
            if cid not in self._slugs
        )
        due = self._slug_retry_due()
        pending: dict[str, tuple[str, str]] = {}
        failed = False
        for cid, old, new in moved:
            if old == new:
                continue
            if not due and self._slug_retry_pending.get(cid) == (old, new):
                # The same move that already failed. Gated here rather than at
                # the caller because a config command rewrites the channel
                # file, so its mtime change must not read as a new event.
                self._slugs[cid] = old
                pending[cid] = (old, new)
                continue
            if self._on_slug_change(old, new) is False:
                # Recording the new slug here would mean this channel never
                # reads as moved again, turning one failed attempt into a
                # permanent miss.
                self._slugs[cid] = old
                pending[cid] = (old, new)
                failed = True
        self._slug_retry_pending = pending
        if failed:
            self._write_retry_deadline(_now() + SLUG_RETRY_INTERVAL_SEC)
        elif not pending:
            self._write_retry_deadline(None)

    def _parse(self) -> dict[str, ChannelConfig]:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # A file mid-save can briefly be invalid JSON; keep the last
            # good config instead of failing. mtime changes again once the
            # edit finishes, so the fix applies on the next read.
            return dict(self._configs)
        if not isinstance(raw, Mapping):
            return {}
        configs: dict[str, ChannelConfig] = {}
        for cid, data in raw.items():
            if not isinstance(data, Mapping):
                continue
            config, rejected = ChannelConfig.lenient_from_dict(cid, data)
            for message in rejected:
                log.warning("채널 설정 값을 읽지 못해 안전한 쪽으로 읽는다 : %s", message)
            configs[cid] = config
        return configs


def _first_alias(value: object) -> str:
    """The knowledge alias, which is one slug.

    A deployed file may hold a list. Reading the first entry keeps such a file
    loading; the rest is dropped because there is nowhere to put a second slug.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)) and value:
        return str(value[0])
    return ""


def channel_slug(channel: str, config: ChannelConfig | None) -> str:
    """The name for this channel's knowledge file and response archive.

    Every DM shares one name so personal conversations do not each grow their
    own knowledge file. `knowledge` comes before `name` so a pair of channels
    can share what they know.
    """
    if is_direct_message_channel(channel):
        return DM_SLUG
    if config is None:
        return channel
    return config.knowledge or config.name or channel


def _reply_ratio(value: object) -> float:
    """channels.json reply_ratio: 1.0 when absent or invalid, else clamped to 0..1."""
    if not isinstance(value, int | float | str) or isinstance(value, bool):
        return 1.0
    try:
        ratio = float(value)
    except (TypeError, ValueError):
        return 1.0
    if ratio != ratio:
        return 1.0
    return min(1.0, max(0.0, ratio))


def _peer_turn_limit(value: object) -> int | None:
    """channels.json peer_turn_limit: None when absent or invalid, 0 turns the limit off, else the limit."""
    if not isinstance(value, int | float | str) or isinstance(value, bool):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None
