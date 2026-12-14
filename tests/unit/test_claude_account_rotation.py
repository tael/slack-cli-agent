"""Claude account rotation on usage limits, before the engine fallback."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from types import SimpleNamespace

from test_engine import SETTINGS, FakeCompleted, RecordingEngine, codex_profile, named, pass_policy

from slack_cli_agent.engine.base import EngineRequest
from slack_cli_agent.engine.claude_accounts import (
    ClaudeAccountRotation,
    _RotatingRunner,
    parse_accounts,
)
from slack_cli_agent.engine.environment import STRICT_ACCOUNT_ENV, ClaudeEnvironmentPolicy
from slack_cli_agent.engine.runner import EngineRunner, FallbackEngine
from slack_cli_agent.engine.switcher import EngineSwitcher


class _LimitEngine(RecordingEngine):
    """Exit code 9 is a usage limit."""

    def parse(self, stdout, stderr, returncode):
        response = super().parse(stdout, stderr, returncode)
        if returncode == 9:
            return dataclasses.replace(response, failure_reason="usage_limit", body="limit")
        return response


def _setup(tmp_path: Path, codes: list[int], clock=lambda: 1000.0):
    profile = codex_profile(tmp_path)
    primary = named(_LimitEngine, "claude")(profile, SETTINGS)
    secondary = named(RecordingEngine, "codex")(profile, SETTINGS)
    account_file = tmp_path / "account"
    account_file.write_text("company\n")
    seen: list[str] = []
    codes_iter = iter(codes)

    def run(cmd, cwd, timeout, env=None):
        seen.append(account_file.read_text().strip())
        return FakeCompleted(stdout="답", returncode=next(codes_iter))

    runner = EngineRunner(SETTINGS, subprocess_runner=run, environment_policy=pass_policy())
    rotation = ClaudeAccountRotation(
        ("company", "personal"), account_file, tmp_path / "acct_state.json", clock=clock,
    )
    switcher = EngineSwitcher(tmp_path / "engine_state.json")
    fallback = FallbackEngine(
        primary, secondary, switcher, _RotatingRunner(runner, primary, rotation))
    return SimpleNamespace(
        fb=fallback, primary=primary, secondary=secondary, rotation=rotation,
        switcher=switcher, seen=seen, account_file=account_file,
    )


def _request() -> EngineRequest:
    return EngineRequest(
        prompt="p", system_prompt="", session_id=None, resume=False,
        model=None, effort="", workdir=Path("/tmp"),
    )


def test_limit_moves_to_next_account_and_retries(tmp_path) -> None:
    t = _setup(tmp_path, [9, 0])
    fb = t.fb
    secondary = t.secondary
    rotation = t.rotation
    switcher = t.switcher
    seen = t.seen
    account_file = t.account_file
    fb._probe_secondary = lambda r: (True, "ok")  # type: ignore[method-assign]
    response = fb.run(_request())
    assert response.ok
    assert seen == ["company", "personal"]
    assert account_file.read_text().strip() == "personal"
    assert not switcher.is_switched()
    assert rotation._state_path.exists()
    assert not secondary.built


def test_all_accounts_limited_falls_back_to_engine(tmp_path) -> None:
    t = _setup(tmp_path, [9, 9, 0, 0])
    fb = t.fb
    secondary = t.secondary
    switcher = t.switcher
    seen = t.seen
    fb._probe_secondary = lambda r: (True, "ok")  # type: ignore[method-assign]
    fb.run(_request())
    assert seen[:2] == ["company", "personal"]
    assert switcher.is_switched()
    assert secondary.built


def test_returns_to_first_account_after_interval(tmp_path) -> None:
    now = [1000.0]
    t = _setup(
        tmp_path, [9, 0, 0], clock=lambda: now[0])
    fb = t.fb
    rotation = t.rotation
    seen = t.seen
    account_file = t.account_file
    fb._probe_secondary = lambda r: (True, "ok")  # type: ignore[method-assign]
    fb.run(_request())
    assert account_file.read_text().strip() == "personal"
    now[0] += 100
    assert rotation.candidates() == ("personal",)
    now[0] += 600
    assert rotation.candidates() == ("company", "personal")
    fb.run(_request())
    assert seen[-1] == "company"
    assert account_file.read_text().strip() == "company"
    assert not rotation._state_path.exists()


def test_failed_return_attempt_restarts_interval(tmp_path) -> None:
    now = [1000.0]
    t = _setup(
        tmp_path, [9, 0, 9, 0], clock=lambda: now[0])
    fb = t.fb
    rotation = t.rotation
    seen = t.seen
    account_file = t.account_file
    fb._probe_secondary = lambda r: (True, "ok")  # type: ignore[method-assign]
    fb.run(_request())
    now[0] += 700
    fb.run(_request())
    assert seen[-2:] == ["company", "personal"]
    assert account_file.read_text().strip() == "personal"
    assert rotation.candidates() == ("personal",)


def test_without_accounts_behavior_is_unchanged(tmp_path) -> None:
    t = _setup(tmp_path, [9, 0, 0])
    fb = t.fb
    primary = t.primary
    rotation = t.rotation
    switcher = t.switcher
    seen = t.seen
    fb.runner = fb.runner._inner  # type: ignore[attr-defined]
    fb._probe_secondary = lambda r: (True, "ok")  # type: ignore[method-assign]
    fb.run(_request())
    assert seen[0] == "company"
    assert switcher.is_switched()
    assert not rotation._state_path.exists()
    assert STRICT_ACCOUNT_ENV not in (primary.built[0].engine_env or {})


def test_parse_accounts_needs_two_valid_names() -> None:
    assert parse_accounts({}) == ()
    assert parse_accounts({"accounts": ["company"]}) == ()
    assert parse_accounts({"accounts": "company"}) == ()
    assert parse_accounts({"accounts": ["company", "../x", "personal"]}) == ("company", "personal")


def _env_source(tmp_path: Path, name: str, *, strict: bool) -> dict[str, str]:
    tokens = tmp_path / "tokens"
    tokens.mkdir(exist_ok=True)
    (tokens / "company").write_text("tok-company\n")
    account = tmp_path / "acct"
    account.write_text(name + "\n")
    source = {
        "PATH": "/usr/bin", "HOME": str(tmp_path), "CLAUDE_CODE_OAUTH_TOKEN": "tok-launch",
        "CLAUDE_ACCOUNT_FILE": str(account), "CLAUDE_TOKEN_DIRS": str(tokens),
    }
    if strict:
        source[STRICT_ACCOUNT_ENV] = "1"
    return source


def test_strict_account_without_token_file_uses_keychain_login(tmp_path) -> None:
    policy = ClaudeEnvironmentPolicy(profile_name="examplebot", home_dir=None)
    env = policy.build(_env_source(tmp_path, "personal", strict=True))
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
    assert env["CLAUDE_ACCOUNT"] == "personal"


def test_strict_account_with_token_file_uses_it(tmp_path) -> None:
    policy = ClaudeEnvironmentPolicy(profile_name="examplebot", home_dir=None)
    env = policy.build(_env_source(tmp_path, "company", strict=True))
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-company"


def test_non_strict_missing_token_file_keeps_launcher_token(tmp_path) -> None:
    policy = ClaudeEnvironmentPolicy(profile_name="examplebot", home_dir=None)
    env = policy.build(_env_source(tmp_path, "personal", strict=False))
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-launch"


def test_account_file_is_replaced_atomically(tmp_path) -> None:
    rotation = ClaudeAccountRotation(
        ("company", "personal"), tmp_path / "account", tmp_path / "state.json")
    rotation.use("personal")
    assert (tmp_path / "account").read_text() == "personal\n"
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []


def test_rotating_runner_is_off_without_accounts(tmp_path) -> None:
    from slack_cli_agent.engine.claude_accounts import rotating_runner

    profile = codex_profile(tmp_path)
    runner = EngineRunner(SETTINGS, environment_policy=pass_policy())
    primary = named(RecordingEngine, "claude")(profile, SETTINGS)
    assert rotating_runner(runner, primary, profile) is runner
