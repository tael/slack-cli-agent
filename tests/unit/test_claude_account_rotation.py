"""Claude account rotation on usage limits, before the engine fallback."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from types import SimpleNamespace

from engine_support import named
from test_engine import (
    SETTINGS,
    FakeCompleted,
    RecordingEngine,
    codex_profile,
    pass_policy,
    profile_with,
)

from slack_cli_agent.engine.base import EngineRequest
from slack_cli_agent.engine.claude_accounts import (
    DEFAULT_COOLDOWN_SEC,
    ClaudeAccountRotation,
    _RotatingRunner,
    parse_accounts,
)
from slack_cli_agent.engine.environment import (
    ACCOUNT_PIN_ENV,
    STRICT_ACCOUNT_ENV,
    ClaudeEnvironmentPolicy,
)
from slack_cli_agent.engine.runner import EngineRunner, FallbackEngine
from slack_cli_agent.engine.switcher import EngineSwitcher
from slack_cli_agent.engine.transcript import claude_project_slug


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
    now[0] += DEFAULT_COOLDOWN_SEC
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
    now[0] += DEFAULT_COOLDOWN_SEC + 100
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


class _SessionFlagEngine(_LimitEngine):
    """Builds the session flag the real CLI gets, so a retry's flag can be checked."""

    def build_command(self, request):
        self.built.append(request)
        flag = "--resume" if request.resume else "--session-id"
        return ["fake-bin", flag, request.session_id, request.prompt]


def _session_setup(tmp_path: Path, codes: list[int], *, creates_session: bool = True):
    home = tmp_path / "home"
    workdir = tmp_path / "work"
    workdir.mkdir()
    profile = profile_with(
        {"type": "claude", "binary": "claude", "model": "m", "home_dir": str(home)},
        tmp_path=tmp_path,
    )
    primary = named(_SessionFlagEngine, "claude")(profile, SETTINGS)
    account_file = tmp_path / "account"
    account_file.write_text("company\n")
    flags: list[tuple[str, str]] = []
    codes_iter = iter(codes)
    projects = home / ".claude" / "projects" / claude_project_slug(workdir)

    def run(cmd, cwd, timeout, env=None):
        flag, session = cmd[1], cmd[2]
        flags.append((flag, session))
        transcript = projects / f"{session}.jsonl"
        if flag == "--session-id" and transcript.exists():
            return FakeCompleted(stdout="", stderr=f"Error: Session ID {session} is already in use.", returncode=1)
        if creates_session:
            projects.mkdir(parents=True, exist_ok=True)
            transcript.write_text("{}\n")
        return FakeCompleted(stdout="답", returncode=next(codes_iter))

    runner = EngineRunner(SETTINGS, subprocess_runner=run, environment_policy=pass_policy())
    rotation = ClaudeAccountRotation(
        ("company", "personal"), account_file, tmp_path / "acct_state.json", clock=lambda: 1000.0,
    )
    return SimpleNamespace(
        rotating=_RotatingRunner(runner, primary, rotation), primary=primary,
        flags=flags, workdir=workdir,
    )


def _session_request(workdir: Path, *, resume: bool = False) -> EngineRequest:
    return EngineRequest(
        prompt="p", system_prompt="", session_id="22222222-2222-2222-2222-222222222222",
        resume=resume, model="m", effort="", workdir=workdir,
    )


def test_retry_resumes_the_session_the_limited_attempt_created(tmp_path) -> None:
    t = _session_setup(tmp_path, [9, 0])
    response = t.rotating.run(t.primary, _session_request(t.workdir))
    assert response.ok
    assert t.flags == [
        ("--session-id", "22222222-2222-2222-2222-222222222222"),
        ("--resume", "22222222-2222-2222-2222-222222222222"),
    ]


def test_retry_reuses_the_session_id_when_the_limited_attempt_left_no_session(tmp_path) -> None:
    t = _session_setup(tmp_path, [9, 0], creates_session=False)
    response = t.rotating.run(t.primary, _session_request(t.workdir))
    assert response.ok
    assert [flag for flag, _ in t.flags] == ["--session-id", "--session-id"]


def test_retry_of_a_resumed_turn_keeps_resuming(tmp_path) -> None:
    t = _session_setup(tmp_path, [9, 0])
    t.rotating.run(t.primary, _session_request(t.workdir, resume=True))
    assert [flag for flag, _ in t.flags] == ["--resume", "--resume"]


def test_warm_up_carries_the_strict_account_env_the_run_uses(tmp_path) -> None:
    t = _session_setup(tmp_path, [0])
    seen: list[EngineRequest] = []
    t.rotating._inner.warm_up = lambda engine, request, timeout_sec=None: seen.append(request)  # type: ignore[method-assign]
    t.rotating.warm_up(t.primary, _session_request(t.workdir))
    assert seen[0].engine_env[STRICT_ACCOUNT_ENV] == "1"


def test_warm_up_is_skipped_when_the_run_would_start_on_another_account(tmp_path) -> None:
    t = _session_setup(tmp_path, [0])
    t.rotating._rotation.use("personal")
    t.rotating._rotation._clock = lambda: 5000.0
    seen: list[EngineRequest] = []
    t.rotating._inner.warm_up = lambda engine, request, timeout_sec=None: seen.append(request)  # type: ignore[method-assign]
    t.rotating.warm_up(t.primary, _session_request(t.workdir))
    assert seen == []


def test_retry_without_a_session_id_starts_a_new_session_each_attempt(tmp_path) -> None:
    t = _session_setup(tmp_path, [9, 0])
    request = dataclasses.replace(_session_request(t.workdir), session_id=None)
    t.primary.new_session_id = iter(  # type: ignore[method-assign]
        ["33333333-3333-3333-3333-333333333333", "44444444-4444-4444-4444-444444444444"]
    ).__next__
    response = t.rotating.run(t.primary, request)
    assert response.ok
    assert [flag for flag, _ in t.flags] == ["--session-id", "--session-id"]
    assert t.flags[0][1] != t.flags[1][1]


def _concurrent_env_setup(tmp_path: Path):
    """Real policy and runner; the shared file is rewritten between `use` and the spawn."""
    tokens = tmp_path / "tokens"
    tokens.mkdir()
    for name in ("company", "personal"):
        (tokens / name).write_text(f"tok-{name}\n")
    profile = codex_profile(tmp_path)
    primary = named(_LimitEngine, "claude")(profile, SETTINGS)
    account_file = tmp_path / "account"
    account_file.write_text("company\n")
    spawned: list[str] = []

    def run(cmd, cwd, timeout, env=None):
        spawned.append((env or {}).get("CLAUDE_CODE_OAUTH_TOKEN", ""))
        return FakeCompleted(stdout="답", returncode=0)

    source = {
        "PATH": "/usr/bin", "HOME": str(tmp_path), "CLAUDE_ACCOUNT_FILE": str(account_file),
        "CLAUDE_TOKEN_DIRS": str(tokens),
    }
    runner = EngineRunner(
        SETTINGS, subprocess_runner=run,
        environment_policy=ClaudeEnvironmentPolicy(profile_name="examplebot", home_dir=None),
        source_env=source,
    )
    rotation = ClaudeAccountRotation(
        ("company", "personal"), account_file, tmp_path / "acct_state.json")
    return primary, _RotatingRunner(runner, primary, rotation), rotation, account_file, spawned


def test_turn_runs_on_its_own_account_when_another_turn_rewrites_the_shared_file(tmp_path) -> None:
    primary, rotating, rotation, account_file, spawned = _concurrent_env_setup(tmp_path)
    real_use = rotation.use

    def use_then_other_turn_switches(name: str) -> None:
        real_use(name)
        account_file.write_text("personal\n")

    rotation.use = use_then_other_turn_switches  # type: ignore[method-assign]
    rotating.run(primary, _request())
    assert spawned == ["tok-company"]


def test_retry_of_a_pinned_request_skips_the_account_found_limited(tmp_path) -> None:
    """A later call of the same turn still carries the turn's pin; it must not try the limited account again."""
    t = _setup(tmp_path, [9, 0, 0])
    pinned = dataclasses.replace(_request(), engine_env={ACCOUNT_PIN_ENV: "company"})
    assert t.fb.runner.run(t.primary, pinned).ok
    assert t.seen == ["company", "personal"]
    assert t.fb.runner.run(t.primary, pinned).ok
    assert t.seen == ["company", "personal", "personal"]


def test_pinned_return_attempt_to_the_first_account_is_kept_once_the_interval_passed(tmp_path) -> None:
    now = [1000.0]
    t = _setup(tmp_path, [9, 0, 0], clock=lambda: now[0])
    t.fb.runner.run(t.primary, _request())
    now[0] += DEFAULT_COOLDOWN_SEC + 100
    pinned = dataclasses.replace(_request(), engine_env={ACCOUNT_PIN_ENV: "company"})
    assert t.fb.runner.run(t.primary, pinned).ok
    assert t.seen[-1] == "company"


def test_limited_account_is_skipped_at_start_until_cooldown_ends(tmp_path) -> None:
    now = [1000.0]
    t = _setup(tmp_path, [9, 0, 0, 0], clock=lambda: now[0])
    t.fb.runner.run(t.primary, _request())
    # Past the return interval, but the first account is still cooling.
    now[0] += 700
    assert t.rotation.candidates() == ("personal",)
    t.fb.runner.run(t.primary, _request())
    assert t.seen == ["company", "personal", "personal"]
    now[0] += 2000
    assert t.rotation.candidates() == ("company", "personal")


def test_cooldown_survives_a_new_rotation_object(tmp_path) -> None:
    now = [1000.0]
    t = _setup(tmp_path, [9, 0], clock=lambda: now[0])
    t.fb.runner.run(t.primary, _request())
    again = ClaudeAccountRotation(
        ("company", "personal"), t.account_file, tmp_path / "acct_state.json",
        clock=lambda: now[0],
    )
    now[0] += 700
    assert again.candidates() == ("personal",)


def test_all_accounts_cooling_still_lists_every_account(tmp_path) -> None:
    now = [1000.0]
    t = _setup(tmp_path, [0], clock=lambda: now[0])
    t.rotation.mark_limited("company", "")
    t.rotation.mark_limited("personal", "")
    assert t.rotation.candidates() == ("company", "personal")


def test_cooldown_follows_the_reset_time_in_the_message(tmp_path, caplog) -> None:
    from datetime import datetime

    from slack_cli_agent.core.timezones import KST
    now = datetime(2030, 1, 1, 10, 0, tzinfo=KST).timestamp()
    t = _setup(tmp_path, [0], clock=lambda: now)
    with caplog.at_level("WARNING"):
        until = t.rotation.mark_limited("company", "You've hit your limit · resets 3pm (Asia/Seoul)")
    assert until == datetime(2030, 1, 1, 15, 0, tzinfo=KST).timestamp()
    assert "resets 3pm" in caplog.text


def test_message_without_reset_time_gets_the_default_cooldown(tmp_path) -> None:
    t = _setup(tmp_path, [0], clock=lambda: 1000.0)
    assert t.rotation.mark_limited("company", "limit reached") == 1000.0 + DEFAULT_COOLDOWN_SEC
