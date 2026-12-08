"""Session store contract. `SessionManager` depends only on this Protocol, not
on `store.SqliteSessionStore`.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, runtime_checkable


class SessionScope(StrEnum):
    """Continuity unit. TTL policy lives in manager."""

    THREAD = "thread"
    CHANNEL = "channel"


@dataclass(frozen=True)
class SessionKey:
    scope: str
    key: str


@dataclass(frozen=True)
class SessionRecord:
    scope: str
    key: str
    session_id: str
    engine: str
    created_at: float
    last_seen_ts: str
    updated_at: float
    workdir: str = ""
    # Runtime environment, scoped to the conversation rather than the speaker;
    # once widened it's never narrowed back.
    model: str = ""
    # The speaker tier (auth/policy.turn_tier) of the turn that opened the
    # session. A resumed engine session keeps the opening turn's instructions:
    # claude ignores --append-system-prompt on --resume, and codex keeps the
    # first turn's instructions in context. So a turn of another tier must not
    # resume it. "" is a row written before this column existed.
    tier: str = ""
    # MCP servers attached so far in this session (comma separated, "*" is all, "" is no record).
    # A resumed turn keeps this union so tools used earlier do not vanish.
    mcp_servers: str = ""
    # Read by the context-threshold reset.
    last_context_tokens: int = 0
    # Fingerprint of the opening turn's system instruction (SystemPromptComposer.instruction_fingerprint).
    # claude --resume ignores --append-system-prompt, so a turn after the instruction files changed differs here
    # and opens a new session. "" is a row from before this column, or a session of an engine without
    # fingerprints (codex, gemini); a turn that supplies a fingerprint never resumes a "" row.
    prompt_fingerprint: str = ""


@runtime_checkable
class SessionStore(Protocol):
    def get(self, key: SessionKey) -> SessionRecord | None:
        """TTL is not this layer's concern; expired records are returned as-is."""

    def put(self, record: SessionRecord) -> None:
        ...

    def touch(self, key: SessionKey, seen_ts: str) -> None:
        """Update only the last-seen Slack timestamp, not `updated_at` (the
        TTL clock). No-op if the record doesn't exist.
        """

    def expire(self, before: float) -> int:
        """Delete records with `updated_at` before the cutoff, returning the count."""
        ...

    def reassign_session_id(
        self,
        key: SessionKey,
        expected_session_id: str,
        engine: str,
        actual_session_id: str,
        now: float,
    ) -> bool:
        """Swap in the ID the engine actually assigned.

        Only updates if the record still matches `expected_session_id` and
        `engine` — if another request already changed it, this is a no-op
        so we don't clobber that change. Returns whether it updated.
        """
        ...
