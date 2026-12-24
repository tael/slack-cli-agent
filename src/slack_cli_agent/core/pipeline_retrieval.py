"""Retrieval stage of RequestPipeline: the excerpts of one turn and which ones its session already holds."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

from ..auth.principal import TurnTier
from ..prompt.retrieval import IndexCache, RetrievalConfig, render_excerpts, retrieve, start_warm
from .turn_composition import TurnComposition, TurnView
from .turn_contention import RETRIEVAL_LOCK, TimedLock

if TYPE_CHECKING:
    from ..session.manager import SessionDecision
    from ..session.ports import SessionKey

# Same name as the pipeline module so log lines keep their %(name)s.
log = logging.getLogger("slack_cli_agent.core.pipeline")

_SENT_KEYS = 1024


class ExcerptStage:
    def __init__(
        self, retrieval_config: Callable[[], RetrievalConfig] | None, composition: TurnComposition,
        monotonic: Callable[[], float],
    ) -> None:
        self._retrieval_config = retrieval_config
        self._composition = composition
        self._monotonic = monotonic
        self._index = IndexCache()
        self._sent: dict[tuple[str, str], set[str]] = {}
        self._lock = TimedLock(RETRIEVAL_LOCK)

    def warm(self) -> threading.Thread | None:
        return start_warm(self._index, self._retrieval_config)

    def restart(self, key: SessionKey, paths: Iterable[str]) -> None:
        """The session was opened anew and has seen only these paths."""
        with self._lock:
            self._sent[(key.scope, key.key)] = set(paths)

    def find(
        self, view: TurnView, key: SessionKey, decision: SessionDecision,
    ) -> tuple[str, tuple[str, ...], dict[str, Any]]:
        """Retrieval excerpts for the request header, worked out once per turn.

        Only an OWNER_TRUSTED turn searches. The query is this request's text
        alone. Paths the system prompt already carries, and paths an earlier
        turn of the same resumed session carried, are left out. The audit
        fields hold sizes and counts, never text.
        """
        if self._retrieval_config is None or view.tier != TurnTier.OWNER_TRUSTED.value:
            return "", (), {}
        try:
            config = self._retrieval_config()
        except Exception:  # a broken setting must not stop the reply
            log.warning("검색 설정을 읽지 못해 이번 턴은 검색하지 않는다", exc_info=True)
            return "", (), {}
        if not config.enabled or config.max_bytes <= 0:
            return "", (), {}
        sent_key = (key.scope, key.key)
        started = self._monotonic()
        try:
            excluded = self._composition.knowledge_paths(view)
            with self._lock:
                if not decision.resume:
                    self._sent.pop(sent_key, None)
                excluded.update(self._sent.get(sent_key, ()))
            found = retrieve(
                view.ctx.text, config, owner_turn=True, index_cache=self._index,
                excluded_paths=excluded,
            )
        except Exception:  # retrieval is optional context, never a reason to fail the turn
            log.warning("검색에 실패해 이번 턴은 발췌 없이 진행한다", exc_info=True)
            return "", (), {"retrieval_count": 0, "retrieval_error": True}
        text = render_excerpts(found)
        paths = tuple(ex.path for ex in found)
        with self._lock:
            if paths:
                self._sent.setdefault(sent_key, set()).update(paths)
            while len(self._sent) > _SENT_KEYS:
                del self._sent[next(iter(self._sent))]
        audit = {
            "retrieval_count": len(found),
            "retrieval_excerpt_bytes": len(text.encode("utf-8")),
            "retrieval_ms": int((self._monotonic() - started) * 1000),
            "retrieval_read_failures": self._index.read_failures,
        }
        return text, paths, audit
