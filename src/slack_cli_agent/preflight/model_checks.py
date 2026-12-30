"""Warns about a codex model the account's model list does not contain."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, ClassVar

from .check import CheckResult, PreflightCheck, PreflightContext

CACHE_NAME = "models_cache.json"


def _served_models(home: Path) -> set[str]:
    """Slugs the codex CLI cached for this login; empty when the cache is absent or unreadable."""
    try:
        data: Any = json.loads((home / CACHE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return set()
    return {m["slug"] for m in models if isinstance(m, dict) and isinstance(m.get("slug"), str)}


class CodexModelListedCheck(PreflightCheck):
    """A model missing from the cache fails every request, and the bot still looks alive.

    The cache is the CLI's own list; no cache says nothing about the model, so it passes.
    """

    name: ClassVar[str] = "codex_model_listed"

    def run(self, ctx: PreflightContext) -> CheckResult:
        bad: list[str] = []
        specs = [ctx.profile.primary_engine]
        if ctx.profile.fallback_engine:
            specs.append(ctx.profile.fallback_engine)
        for spec in specs:
            if spec.type != "codex":
                continue
            home = spec.home_dir or Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
            served = _served_models(home)
            if not served:
                continue
            for model in (spec.model, *spec.model_fallbacks):
                if model and model not in served:
                    bad.append(f"codex 모델 {model} 이 계정의 모델 목록에 없다 : {home / CACHE_NAME}")
        if bad:
            return CheckResult(ok=False, detail="; ".join(bad), fatal=False)
        return CheckResult(ok=True, detail="codex 모델 목록 점검 통과")
