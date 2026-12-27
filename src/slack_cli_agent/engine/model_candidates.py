"""The models one request may try, in order."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..core.errors import ConfigError

if TYPE_CHECKING:
    from .base import Engine, EngineRequest


def model_candidates(engine: Engine, request: EngineRequest) -> list[str]:
    """The requested model first, then the turn's own fallback and the engine's fallback models without repeats."""
    primary = request.model or ""
    try:
        spec = engine.spec
    except ConfigError:
        spec = None
    # getattr with a default: an engine implementation or double without
    # model_fallbacks runs the requested model alone.
    fallbacks = getattr(spec, "model_fallbacks", ())
    candidates = [primary]
    if request.fallback_model and request.fallback_model != primary:
        candidates.append(request.fallback_model)
    for model in fallbacks:
        if model and model != primary and model not in candidates:
            candidates.append(model)
    return candidates
