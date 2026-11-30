"""What RequestPipeline needs from its collaborators.

Each Protocol lists only the methods the pipeline actually calls, so a test
stand-in can be passed and still be checked against what the pipeline uses.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Protocol

from ..auth.principal import Principal
from ..config.channel import ChannelConfig
from ..slack.transcript import CurrentMessage

if TYPE_CHECKING:
    from ..slack.publisher import PostReceipt


class AccessPolicyPort(Protocol):
    def principal_for(self, channel: str, user: str, message_ts: str = "") -> Principal: ...

    def model_for(self, principal: Principal) -> str: ...

    def effort_for(self, principal: Principal, prompt: str) -> str: ...

    def is_full_authority(self, principal: Principal) -> bool: ...

    def may_disclose_mechanism(self, principal: Principal) -> bool: ...


class TranscriptPort(Protocol):
    def thread_transcript(
        self,
        channel: str,
        thread_ts: str,
        before_ts: str | float | None,
        scope: str = "thread",
        after_ts: str | float | None = None,
        exclude_self: bool = False,
    ) -> str: ...

    def with_history(self, transcript: str, current: CurrentMessage) -> str: ...


class PublisherPort(Protocol):
    def apply_elapsed_model_line(self, body: str, model: str, rich: bool) -> str: ...

    def apply_elapsed_footer(self, body: str, rich: bool, *, elapsed: float | None) -> str: ...

    def post(
        self, channel: str, thread_ts: str, text: str, rich: bool, *, flat: bool = False
    ) -> str | None: ...

    def post_receipt(
        self, channel: str, thread_ts: str, text: str, rich: bool, *, flat: bool = False
    ) -> PostReceipt | None: ...

    def update(self, channel: str, ts: str, text: str, rich: bool) -> list[str]: ...


class ThreadLedgerPort(Protocol):
    def append(
        self, channel: str, thread_ts: str, *, ts: str, asker: str, question: str, answer: str
    ) -> None: ...

    def render(self, channel: str, thread_ts: str, max_chars: int = 6000) -> str: ...


class AuditPort(Protocol):
    def record(self, kind: str, *, channel: str = "", thread_ts: str = "", **fields: Any) -> None: ...

    def record_request(
        self,
        *,
        channel: str,
        thread_ts: str,
        message_ts: str,
        session_id: str,
        resumed: bool,
        model: str,
        effort: str,
        elapsed: float,
        ok: bool,
        first_reaction_sec: float | None = None,
        queue_wait_sec: float | None = None,
        usage: Mapping[str, Any] | None = None,
        user: str = "",
        turns: int | None = None,
        **extra: Any,
    ) -> None: ...


class ChannelLookupPort(Protocol):
    def get(self, channel_id: str) -> ChannelConfig | None: ...


class ReactionPort(Protocol):
    def mark_processing(self, channel: str, ts: str) -> None: ...

    def mark_done(self, channel: str, ts: str) -> None: ...
