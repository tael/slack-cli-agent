"""Decides session scope/TTL and whether context needs rebuilding.

This module only decides *whether* and *from when* to reread; actually
rereading Slack history is TranscriptBuilder's job. Slack itself is the
source of truth, not the session file — a session only ever saw the turns
the bot actually processed, never messages people exchanged among
themselves, so even a resumed session needs anything since `after_ts`
read back in.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace

from ..config.settings import RuntimeSettings
from .ports import SessionKey, SessionRecord, SessionScope, SessionStore

# A fresh session hits the same subscription limit, so this reason is
# excluded from retry. Must match the failure string the engine layer returns.
USAGE_LIMIT_REASON = "usage_limit"
#: The engine refused before running because it can't hold the requested
#: guarantee. Shared with EngineRunner, which writes it.
CAPABILITY_UNMET_REASON = "capability_unmet"
#: Engine login lapsed. Also used by EngineSwitcher as its switch trigger name.
AUTH_FAILURE_REASON = "auth_failure"
#: The configured model is not served to this account; every request with it fails.
MODEL_UNSUPPORTED_REASON = "model_unsupported"
#: Settings file missing or empty, so no command could be built.
#: Must match EngineRunner.ENGINE_CONFIG_REASON -- kept a
#: literal here rather than imported, same reason as USAGE_LIMIT_REASON above.
ENGINE_CONFIG_REASON = "engine_config"

#: The model refused the prompt itself; only changing the prompt text helps.
#: Must match the failure_reason literal in ClaudeEngine.parse.
MODEL_REFUSAL_REASON = "model_refusal"

#: Failures a new session can't get past -- properties of the engine, the
#: account, its settings, or the prompt text, not of the session.
NO_RETRY_REASONS = frozenset({
    USAGE_LIMIT_REASON, CAPABILITY_UNMET_REASON, AUTH_FAILURE_REASON, ENGINE_CONFIG_REASON,
    MODEL_REFUSAL_REASON, MODEL_UNSUPPORTED_REASON,
})


@dataclass(frozen=True)
class SessionDecision:
    session_id: str
    resume: bool
    rebuild_full: bool
    after_ts: str | None
    mcp_servers: str = ""
    #: Why a new session was opened. "threshold" is the context-threshold reset; "" means no record or expired.
    reset_reason: str = ""
    previous_context_tokens: int = 0

#: SessionDecision.reset_reason value; goes verbatim into the audit field context_reset_reason.
THRESHOLD_RESET_REASON = "threshold"
#: The system-instruction fingerprint of the opening turn differs from this turn's.
SYSTEM_PROMPT_RESET_REASON = "system_prompt"


def _default_new_session_id() -> str:
    """Only for callers that build a manager without an engine. Real wiring
    passes the engine's own generator -- a format this side invents is a guess
    about what that engine accepts."""
    return str(uuid.uuid4())


class SessionManager:
    def __init__(
        self,
        store: SessionStore,
        settings: RuntimeSettings,
        now: Callable[[], float] = time.time,
        new_session_id: Callable[[], str] = _default_new_session_id,
    ) -> None:
        self._store = store
        self._settings = settings
        self._now = now
        self._new_session_id = new_session_id

    def resolve(
        self, key: SessionKey, engine: str, tier: str = "", fingerprint: str = "",
        legacy_engines: tuple[str, ...] = (),
    ) -> SessionDecision:
        """Decide whether this conversation has a session to resume.

        No record, expired TTL, an engine mismatch (passing another
        engine's session ID through would break resumption), or a speaker
        tier other than the one that opened the session all start a new
        session with a full rebuild. Otherwise resume: TTL is renewed and
        last-seen becomes `after_ts`.

        `legacy_engines` are names an older row may carry for `engine`. Such a
        row counts as a match and is rewritten under `engine` when resumed.

        The tier check exists because a resumed session keeps the opening
        turn's instructions. claude drops --append-system-prompt on --resume,
        so a turn of another tier would run under those. The full rebuild reads the
        thread back from Slack, so the conversation still carries. An empty
        `tier` skips the check, for callers that have no speaker.

        `fingerprint` is the same check for the instruction text itself: the
        system prompt with its per-turn values left out. A prompt file edited
        after the session opened gives a different fingerprint, and resuming
        would keep the old text. An empty `fingerprint` skips the
        check: the caller has none, or its engine re-sends this turn's
        instructions on a resumed turn anyway (codex, gemini). A row from
        before the column holds "", which no fingerprint matches, so it opens
        a new session once: which instructions it opened with is unknown.
        """
        now = self._now()
        record = self._store.get(key)
        if record is not None and record.engine in legacy_engines:
            record = replace(record, engine=engine)
        if record is not None and self._is_valid(record, key.scope, now, engine, tier):
            if fingerprint and record.prompt_fingerprint != fingerprint:
                return replace(
                    self._start_new(key, engine, now, tier, fingerprint),
                    reset_reason=SYSTEM_PROMPT_RESET_REASON,
                )
            if self._over_context_threshold(record):
                try:
                    started = self._start_new(key, engine, now, tier, fingerprint)
                except Exception:  # noqa: BLE001
                    started = None
                if started is not None:
                    return replace(
                        started,
                        reset_reason=THRESHOLD_RESET_REASON,
                        previous_context_tokens=record.last_context_tokens,
                    )
            self._store.put(self._renew(record, now))
            return SessionDecision(
                session_id=record.session_id,
                resume=True,
                rebuild_full=False,
                after_ts=record.last_seen_ts or None,
                mcp_servers=record.mcp_servers,
            )
        return self._start_new(key, engine, now, tier, fingerprint)

    def unfinished_session(self, key: SessionKey) -> str:
        """The stored session ID when no turn has finished on it, else "".

        An engine that dies while starting leaves such a row without ever
        creating the session, and resuming that ID can only fail.
        """
        record = self._store.get(key)
        return record.session_id if record is not None and not record.last_seen_ts else ""

    def reset(
        self, key: SessionKey, engine: str, tier: str = "", fingerprint: str = "",
    ) -> SessionDecision:
        """Force a fresh session for a conversation whose continuity broke."""
        return self._start_new(key, engine, self._now(), tier, fingerprint)

    def adopt_engine_session(
        self, key: SessionKey, expected_session_id: str, engine: str, actual_session_id: str
    ) -> bool:
        """Record the session ID the engine assigned itself, when it doesn't
        honor the one we generated. Without this, the next request tries to
        resume with an ID the engine doesn't recognize and loses context.
        """
        if not actual_session_id or actual_session_id == expected_session_id:
            return False
        return self._store.reassign_session_id(
            key, expected_session_id, engine, actual_session_id, self._now()
        )

    def forget(self, key: SessionKey, session_id: str) -> None:
        """Makes the next turn open a new session: the engine ended before it recorded this one.

        The row stays without an engine name, which no engine matches. Does nothing if the
        session id differs (another turn opened a new session meanwhile).
        """
        record = self._store.get(key)
        if record is not None and record.session_id == session_id:
            self._store.put(replace(record, engine=""))

    def last_turn_at(self, key: SessionKey) -> float:
        """When this conversation's last engine turn started or was adopted; 0 without a session."""
        record = self._store.get(key)
        return record.updated_at if record is not None else 0.0

    def touch(self, key: SessionKey, seen_ts: str) -> None:
        self._store.touch(key, seen_ts)

    def record_turn(
        self, key: SessionKey, session_id: str, *, mcp_servers: str, context_tokens: int
    ) -> None:
        """Store the MCP servers and per-call context tokens of the finished turn on the session.

        Does nothing if the session id differs (another turn opened a new session meanwhile).
        """
        record = self._store.get(key)
        if record is None or record.session_id != session_id:
            return
        self._store.put(replace(
            record, mcp_servers=mcp_servers, last_context_tokens=max(0, int(context_tokens)),
        ))

    def _over_context_threshold(self, record: SessionRecord) -> bool:
        limit = getattr(self._settings, "context_reset_tokens", 0) or 0
        return limit > 0 and record.last_context_tokens >= limit

    def should_retry_with_new_session(self, failure_reason: str) -> bool:
        """Some failures hit the same wall on a fresh session, so retrying
        only doubles the cost. See NO_RETRY_REASONS."""
        return failure_reason not in NO_RETRY_REASONS

    def _is_valid(
        self, record: SessionRecord, scope: str, now: float, engine: str, tier: str = ""
    ) -> bool:
        if record.engine != engine:
            return False
        # A row from before the tier column holds "", which no tier matches:
        # which instructions that session opened with is unknown.
        if tier and record.tier != tier:
            return False
        ttl = self._ttl_seconds(scope)
        return (now - record.updated_at) < ttl

    def _ttl_seconds(self, scope: str) -> float:
        if scope == SessionScope.CHANNEL:
            return self._settings.channel_session_ttl_days * 86400
        return self._settings.session_ttl_hours * 3600

    def _renew(self, record: SessionRecord, now: float) -> SessionRecord:
        return replace(record, updated_at=now)

    def _start_new(
        self, key: SessionKey, engine: str, now: float, tier: str = "", fingerprint: str = "",
    ) -> SessionDecision:
        session_id = self._new_session_id()
        self._store.put(SessionRecord(
            scope=key.scope,
            key=key.key,
            session_id=session_id,
            engine=engine,
            created_at=now,
            last_seen_ts="",
            updated_at=now,
            tier=tier,
            prompt_fingerprint=fingerprint,
        ))
        return SessionDecision(
            session_id=session_id, resume=False, rebuild_full=True, after_ts=None,
        )
