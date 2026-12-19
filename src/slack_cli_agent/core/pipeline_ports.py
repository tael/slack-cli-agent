"""What RequestPipeline needs from its collaborators.

Each Protocol lists only the methods the pipeline actually calls, so a test
stand-in can be passed and still be checked against what the pipeline uses.

The runtime-checkable ones are optional capabilities: the pipeline asks with
isinstance and skips the step when a collaborator lacks it, so a plugin or a
stand-in without the method still runs the turn.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from ..auth.principal import Principal
from ..config.channel import ChannelConfig
from ..slack.transcript import CurrentMessage

if TYPE_CHECKING:
    from ..config.profile import AgentDefinition
    from ..engine.base import Engine, Usage
    from ..prompt.sections import CompositionContext
    from ..slack.publisher import PostReceipt


class AccessPolicyPort(Protocol):
    def principal_for(
        self, channel: str, user: str, message_ts: str = "", bot_id: str = "",
    ) -> Principal: ...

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

    def with_history(self, transcript: str, current: CurrentMessage, recent: str = "") -> str: ...

    def recent_roots(
        self, channel: str, current_ts: str, exclude_ts: frozenset[str] = frozenset(), light: bool = False
    ) -> str: ...


class PublisherPort(Protocol):
    def apply_elapsed_model_line(self, body: str, model: str, rich: bool) -> str: ...

    def post(
        self, channel: str, thread_ts: str, text: str, rich: bool, *, flat: bool = False
    ) -> str | None: ...

    def post_receipt(
        self, channel: str, thread_ts: str, text: str, rich: bool, *, flat: bool = False
    ) -> PostReceipt | None: ...

    def update(self, channel: str, ts: str, text: str, rich: bool) -> list[str]: ...


@runtime_checkable
class ElapsedFooterPublisher(Protocol):
    def apply_elapsed_footer(self, body: str, rich: bool, *, elapsed: float | None) -> str: ...


@runtime_checkable
class StatsFooterPublisher(Protocol):
    def apply_stats_footer(
        self,
        body: str,
        model: str,
        rich: bool,
        *,
        elapsed: float | None,
        effort: str | None,
        usage: Usage | None,
        subagents: Sequence[str] | None = None,
        tools_used: Sequence[str] | None = None,
        tools_blocked: Sequence[str] | None = None,
        tools_failed: Sequence[str] | None = None,
    ) -> str: ...


@runtime_checkable
class MessageDeleter(Protocol):
    def delete(self, channel: str, ts: str) -> None: ...


@runtime_checkable
class RequestHeaderComposer(Protocol):
    """Moves the per-request values out of the system prompt into a header
    on the user prompt."""

    def request_header(self, ctx: CompositionContext) -> str: ...


@runtime_checkable
class MovedKnowledgeComposer(Protocol):
    """Names the channel-only knowledge that a request_header composition
    leaves out of the system prompt."""

    def moved_knowledge(self, ctx: CompositionContext) -> str: ...


@runtime_checkable
class KnowledgePathComposer(Protocol):
    """Names the knowledge documents a request's system prompt already carries."""

    def knowledge_paths(self, ctx: CompositionContext) -> tuple[str, ...]: ...


@runtime_checkable
class GuidanceComposer(Protocol):
    """Names the conditional guidance documents a request's words picked."""

    def turn_guidance(self, ctx: CompositionContext) -> str: ...


@runtime_checkable
class FingerprintComposer(Protocol):
    def instruction_fingerprint(self, ctx: CompositionContext) -> str: ...


@runtime_checkable
class ChannelListing(Protocol):
    def all(self) -> Mapping[str, ChannelConfig]: ...


@runtime_checkable
class OpeningInstructionsEngine(Protocol):
    def resumes_with_opening_instructions(self) -> bool: ...


@runtime_checkable
class AdvisorEngine(Protocol):
    def advisor_model(self) -> str: ...


@runtime_checkable
class AgentTableEngine(Protocol):
    def agent_table(self) -> Mapping[str, AgentDefinition]: ...


@runtime_checkable
class FallbackPair(Protocol):
    """An engine that hands a turn to a second engine when the first fails."""

    secondary: Engine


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

    def clear_watch(self, channel: str, ts: str) -> object: ...
