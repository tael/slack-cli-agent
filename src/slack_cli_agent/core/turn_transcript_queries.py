"""Per-turn reads of an engine transcript, for the footer, the audit and self-heal."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..engine.codex_rollout import rollout_items
from ..engine.transcript import BlockedToolCall, ClaudeTranscriptReader, CodexTranscriptReader
from ..engine.turn_progress import TurnProgress, read_turn_progress
from .pipeline_finish_review import CodexReviewSource

if TYPE_CHECKING:
    from ..config.profile import EngineSpec, Profile
    from ..config.settings import RuntimeSettings
    from ..engine.transcript import SessionTranscriptReader, TranscriptReaderRegistry


class TurnTranscriptQueries:
    """Mixin for Application: each query asks the turn's transcript reader and
    gives None when that engine's reader has no such method."""

    if TYPE_CHECKING:
        _profile: Profile
        _settings: RuntimeSettings
        _transcript_readers: TranscriptReaderRegistry

        def transcript_reader(self, engine: str) -> SessionTranscriptReader: ...

        def _engine_spec_for(self, engine: str) -> EngineSpec | None: ...

    def _footer_reader(self, engine: str, workdir: Path | None) -> Any:
        """The transcript dir follows the cwd the engine ran in, as in _transcript_file_path."""
        if workdir is None or workdir.resolve() == Path(self._profile.work_root).resolve():
            return self.transcript_reader(engine)
        spec = self._engine_spec_for(engine)
        return self._transcript_readers.create(spec.type if spec is not None else engine, workdir, spec=spec)

    def _turn_subagent_names(
        self, engine: str, session_id: str, workdir: Path | None, since_ts: float,
    ) -> tuple[str, ...] | None:
        """Subagents the turn delegated to. None when the engine's reader cannot tell."""
        find = getattr(self._footer_reader(engine, workdir), "turn_subagent_names", None)
        return find(session_id, since_ts) if find else None

    def _turn_tool_usage(
        self, engine: str, session_id: str, workdir: Path | None, since_ts: float,
    ) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
        """(called, blocked) tool names of the turn. None when the engine's reader cannot tell."""
        find = getattr(self._footer_reader(engine, workdir), "turn_tool_usage", None)
        return find(session_id, since_ts) if find else None

    def _turn_failed_tools(
        self, engine: str, session_id: str, workdir: Path | None, since_ts: float,
    ) -> tuple[str, ...] | None:
        """Failed tool names of the turn. None when the engine's reader cannot tell."""
        find = getattr(self._footer_reader(engine, workdir), "turn_failed_tool_names", None)
        return find(session_id, since_ts) if find else None

    def _turn_model_name(
        self, engine: str, session_id: str, workdir: Path | None, since_ts: float,
    ) -> str | None:
        """Model the turn ran on, for engines whose own output omits it."""
        find = getattr(self._footer_reader(engine, workdir), "turn_model", None)
        return find(session_id, since_ts) if find else None

    def _turn_codex_items(
        self, engine: str, session_id: str, workdir: Path | None, since_ts: float,
    ) -> list[dict[str, Any]] | None:
        """Rollout items of the turn, None unless the engine's reader is codex's."""
        reader = self._footer_reader(engine, workdir)
        return rollout_items(reader, session_id, since_ts) if isinstance(reader, CodexTranscriptReader) else None

    def _codex_review_source(self) -> CodexReviewSource:
        return CodexReviewSource(
            items=self._turn_codex_items, timeout_sec=self._settings.request_timeout_sec,
            state_dir=self._profile.state_dir,
        )

    def _turn_blocked_calls(
        self, engine: str, session_id: str, workdir: Path | None, since_ts: float,
    ) -> tuple[BlockedToolCall, ...] | None:
        """Blocked tool calls of the turn with input and reason. None when the engine's reader cannot tell."""
        find = getattr(self._footer_reader(engine, workdir), "turn_blocked_calls", None)
        return find(session_id, since_ts) if find else None

    def _turn_progress(
        self, engine: str, session_id: str, workdir: Path | None, since_ts: float,
    ) -> TurnProgress | None:
        """What a cut-off turn had done. None unless the engine's reader is Claude's."""
        reader = self._footer_reader(engine, workdir)
        return read_turn_progress(reader, session_id, since_ts) if isinstance(reader, ClaudeTranscriptReader) else None
