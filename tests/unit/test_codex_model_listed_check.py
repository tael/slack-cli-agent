import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from slack_cli_agent.preflight.check import CheckResult, PreflightContext
from slack_cli_agent.preflight.model_checks import CodexModelListedCheck


def _run(model: str, home: Path) -> CheckResult:
    spec = SimpleNamespace(type="codex", model=model, model_fallbacks=(), home_dir=home)
    profile: Any = SimpleNamespace(primary_engine=spec, fallback_engine=None)
    return CodexModelListedCheck().run(PreflightContext(profile=profile))


def test_unlisted_model_warns_without_blocking(tmp_path: Path) -> None:
    (tmp_path / "models_cache.json").write_text(json.dumps({"models": [{"slug": "gpt-6.2-sol"}]}))
    result = _run("gpt-5.6-sol", tmp_path)
    assert not result.ok and not result.fatal


def test_listed_model_and_missing_cache_pass(tmp_path: Path) -> None:
    assert _run("gpt-6.2-sol", tmp_path).ok
    (tmp_path / "models_cache.json").write_text(json.dumps({"models": [{"slug": "gpt-6.2-sol"}]}))
    assert _run("gpt-6.2-sol", tmp_path).ok
