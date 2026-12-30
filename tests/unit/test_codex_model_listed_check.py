import json
from pathlib import Path

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.preflight.check import CheckResult, PreflightContext
from slack_cli_agent.preflight.model_checks import CodexModelListedCheck


def _run(model: str, home: Path) -> CheckResult:
    profile = Profile.from_dict({
        "name": "example",
        "primary_engine": {"type": "codex", "binary": str(home / "codex"), "model": model,
                           "home_dir": str(home)},
        "owner_user_id": "U1",
        "troubleshoot_channel": "C1",
        "state_dir": str(home / "state"),
    })
    return CodexModelListedCheck().run(PreflightContext(profile=profile))


def test_unlisted_model_warns_without_blocking(tmp_path: Path) -> None:
    (tmp_path / "models_cache.json").write_text(json.dumps({"models": [{"slug": "gpt-6.2-sol"}]}))
    result = _run("gpt-5.6-sol", tmp_path)
    assert not result.ok and not result.fatal


def test_listed_model_and_missing_cache_pass(tmp_path: Path) -> None:
    assert _run("gpt-6.2-sol", tmp_path).ok
    (tmp_path / "models_cache.json").write_text(json.dumps({"models": [{"slug": "gpt-6.2-sol"}]}))
    assert _run("gpt-6.2-sol", tmp_path).ok
