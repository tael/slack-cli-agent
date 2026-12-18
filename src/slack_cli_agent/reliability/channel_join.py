"""Joins the registered channels marked `"join": true` once at start.

A turn can't read the bot token, so only the process that holds it can call
conversations.join.

Slack answers ok for a channel the bot is already in, so running this on
every start is safe. DMs and private channels can't be joined this way; a DM
is skipped and a private channel's error goes to the audit log.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from slack_cli_agent.slack.call_errors import SLACK_CALL_ERRORS

from ..config.channel import ChannelConfig
from ..core.channel_kind import is_direct_message_channel
from ..observability.audit import IncidentKind

log = logging.getLogger(__name__)

#: The channel-file key, kept in ChannelConfig.extra.
JOIN_KEY = "join"


class _Channels(Protocol):
    def all(self) -> Mapping[str, ChannelConfig]: ...


@dataclass
class JoinReport:
    joined: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)


def wants_join(config: ChannelConfig | None) -> bool:
    # Only a real true: a hand-written "false" string must not read as yes.
    return config is not None and config.extra.get(JOIN_KEY) is True


def join_registered_channels(
    client: Any,
    channels: _Channels,
    *,
    audit: Callable[..., None],
) -> JoinReport:
    report = JoinReport()
    for cid, config in channels.all().items():
        if not wants_join(config) or is_direct_message_channel(cid):
            continue
        try:
            client.conversations_join(channel=cid)
        except SLACK_CALL_ERRORS as error:  # one failed channel must not stop the rest
            reason = str(error)[:200]
            report.failed[cid] = reason
            log.warning("채널에 참여하지 못했다 : %s %s", cid, reason)
            audit(IncidentKind.CHANNEL_JOIN_FAILED, channel=cid, error=reason)
            continue
        report.joined.append(cid)
        log.info("채널에 참여했다 : %s %s", cid, config.name)
        audit(IncidentKind.CHANNEL_JOIN, channel=cid)
    return report


#: A self-join marker is honoured for this long. The join event reaches the
#: ingress within seconds; the window only has to outlast that delay.
SELF_JOIN_WINDOW = 300.0


def _marker_dir() -> Path:
    base = os.environ.get("SCA_STATE_DIR") or str(Path.home() / ".oyajichi")
    return Path(base) / "tmp" / "self_join"


def mark_self_join(channel: str) -> None:
    """Records that this bot joined `channel` on its own, to read it.

    The ingress sees the same join as an invite with no inviter and would post
    an unregistered-channel notice into the channel. The worker that joined
    and the ingress are different processes, so the marker is a file.
    """
    try:
        directory = _marker_dir()
        directory.mkdir(parents=True, exist_ok=True)
        (directory / channel).write_text(str(time.time()), encoding="utf-8")
    except OSError as exc:
        log.warning("자가 가입 표식을 남기지 못했다 : %s %s", channel, exc)


def consume_self_join(channel: str) -> bool:
    """True once for a join this bot made itself within SELF_JOIN_WINDOW."""
    path = _marker_dir() / channel
    try:
        stamp = float(path.read_text(encoding="utf-8"))
        path.unlink(missing_ok=True)
    except (OSError, ValueError):
        return False
    return time.time() - stamp <= SELF_JOIN_WINDOW
