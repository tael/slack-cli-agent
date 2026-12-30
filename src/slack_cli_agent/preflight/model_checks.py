"""Warns about a model the account's model list does not contain."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, ClassVar

from ..config.profile import Profile
from ..engine.registry import default_registry
from .check import CheckResult, PreflightCheck, PreflightContext


def _served_models(cache: Path) -> set[str]:
    """Slugs the codex CLI cached for this login; empty when the cache is absent or unreadable."""
    try:
        data: Any = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return set()
    return {m["slug"] for m in models if isinstance(m, dict) and isinstance(m.get("slug"), str)}


def _engine_specs(profile: Profile) -> list[Any]:
    return [s for s in (profile.primary_engine, profile.fallback_engine) if s]


class CodexModelListedCheck(PreflightCheck):
    """A model missing from the cache fails every request, and the bot still looks alive.

    The cache is the CLI's own list; no cache says nothing about the model, so it passes.
    """

    name: ClassVar[str] = "codex_model_listed"

    def run(self, ctx: PreflightContext) -> CheckResult:
        bad: list[str] = []
        engines = default_registry()
        for spec in _engine_specs(ctx.profile):
            engine_class = engines.engine_class(spec.type)
            cache_file = getattr(engine_class, "MODELS_CACHE_FILE", None)
            if not cache_file:
                continue
            home = spec.home_dir or Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
            served = _served_models(home / cache_file)
            if not served:
                continue
            for model in (spec.model, *spec.model_fallbacks):
                if model and model not in served:
                    bad.append(f"{spec.type} 모델 {model} 이 계정의 모델 목록에 없다 : {home / cache_file}")
        if bad:
            return CheckResult(ok=False, detail="; ".join(bad), fatal=False)
        return CheckResult(ok=True, detail="codex 모델 목록 점검 통과")
