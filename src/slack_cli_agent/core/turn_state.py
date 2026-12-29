"""State of one request, handed between the stages of RequestPipeline."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..auth.principal import Principal
from ..config.channel import ChannelConfig
from ..engine.base import EngineRequest, EngineResponse
from ..engine.tool_selection import ToolSelection
from ..guard.mentions import Recipient
from ..observability.progress import EtaCard
from ..observability.request_timing import RequestTiming
from ..observability.stage_marks import StageMarks
from ..session.manager import SessionDecision
from ..session.ports import SessionKey
from .auto_resume import ResumeSignal
from .context import RequestContext
from .intake_ack import IntakeAck


@dataclass
class _Turn:
    """One request's state, handed from each stage of `_handle` to the next."""

    ctx: RequestContext
    start: float
    # Wall clock alone can't distinguish "actually slow" from "device slept".
    mono_start: float
    stages: StageMarks
    principal: Principal
    model: str
    effort: str
    config: ChannelConfig | None
    workdir: Path
    rich: bool
    # flat_reply: a top-level message is answered at top level, a thread reply in its thread.
    flat: bool
    # Thread reply that is also sent to the channel (broadcast_reply).
    broadcast: bool
    channel_mode: str
    channel_slug: str
    chat_level: str
    scope: str
    tier: str
    tools: ToolSelection
    delegation: bool
    key: SessionKey
    fingerprint: str
    decision: SessionDecision
    run_id: str
    mcp_selection: frozenset[str] | None
    progress_log: Path | None
    request: EngineRequest
    reach: tuple[bool, tuple[str, ...]]
    context_reset: bool
    context_reset_reason: str
    # Rendered retrieval excerpts, their paths and the audit fields. Worked out
    # once: the new-session retry composes again and must not search again.
    excerpts: str = ""
    excerpt_paths: tuple[str, ...] = ()
    retrieval_audit: dict[str, Any] = field(default_factory=dict)
    auto_resume_audit: dict[str, Any] = field(default_factory=dict)
    # Audit fields of a turn answered without the engine session (pipeline_greeting).
    fast_path: dict[str, Any] = field(default_factory=dict)
    eta_card: EtaCard = field(default_factory=EtaCard)
    # The run_id of the attempt before a session reset, kept so its
    # background work stays watched after the retry mints a new name.
    earlier_run_id: str = ""
    # False when the history read failed: the session keeps its last_seen_ts so the
    # next resume reads the span again.
    history_read_ok: bool = True
    ack: IntakeAck | None = None
    response: EngineResponse = field(init=False)
    # Every engine call that may have run tools for this answer: the render
    # check reads them together, since a rerun can post what the first
    # call only rendered, or render what the first call never touched.
    calls: list[EngineResponse] = field(default_factory=list)
    engine_start: float = 0.0
    engine_end: float = 0.0
    elapsed: float = 0.0
    mono_elapsed: float = 0.0
    timing: RequestTiming | None = None

    @property
    def broadcast_kwargs(self) -> dict[str, bool]:
        """Passed to the publisher only when broadcast_reply is on, so the
        default call stays what it was."""
        return {"broadcast": True} if self.broadcast else {}


@dataclass(frozen=True)
class AwaitingState:
    """Whether the reply waits on an answer, and what said so."""

    waiting: bool
    by: str


@dataclass(frozen=True)
class _Draft:
    """The answer after guards and control tags, before it is rendered for Slack."""

    body: str
    watch_desc: str
    watch_due_raw: str | None
    closing: bool
    had_nowatch: bool
    recipient: Recipient | None
    resume: ResumeSignal
    awaiting: AwaitingState | None = None
    # Timestamps of the later messages this body also answers.
    absorbed: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Delivery:
    posted: bool
    # The thread parent the answer went under, "" when nothing went up.
    ts: str
    # The answer's own message ts, one per chunk.
    parts: tuple[str, ...]
    # What the posted message holds, after the publisher's own rewrites.
    body: str
    error: str = ""


@dataclass(frozen=True)
class _AnswerFields:
    """What a posted reply leaves in its audit row for the review paths."""

    body: str
    question: str
    parts: tuple[str, ...]
