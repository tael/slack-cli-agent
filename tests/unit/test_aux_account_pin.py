"""Helper claude processes run on the account the turn is pinned to, not on the shared account file."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_claude_account_rotation import _request, _setup
from test_pipeline import build_pipeline, make_ctx, ok_response
from test_plan_prestart import FLOW_ENV, _Host, _turn

from slack_cli_agent.core.fast_ack_wiring import fast_ack_environment
from slack_cli_agent.engine.environment import ACCOUNT_PIN_ENV, ClaudeEnvironmentPolicy
from slack_cli_agent.engine.invokers import DirectInvoker

TOKEN_KEY = "CLAUDE_CODE_OAUTH_TOKEN"


def _accounts(tmp_path: Path, shared: str) -> dict[str, str]:
    tokens = tmp_path / "tokens"
    tokens.mkdir(exist_ok=True)
    (tokens / "company").write_text("tok-company\n")
    (tokens / "personal").write_text("tok-personal\n")
    account_file = tmp_path / "claude_account"
    account_file.write_text(shared + "\n")
    return {
        "PATH": "/usr/bin", "HOME": str(tmp_path), TOKEN_KEY: "tok-launch",
        "CLAUDE_ACCOUNT_FILE": str(account_file), "CLAUDE_TOKEN_DIRS": str(tokens),
    }


def _with_process_env(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    for key, value in env.items():
        monkeypatch.setenv(key, value)


class TestEnvironmentPolicy:
    def test_a_pinned_account_without_a_token_file_drops_the_launcher_token(self, tmp_path: Path) -> None:
        source = {**_accounts(tmp_path, "company"), ACCOUNT_PIN_ENV: "keychain-only"}
        env = ClaudeEnvironmentPolicy("bot", None).build(source)
        assert TOKEN_KEY not in env


class TestPlanPrestart:
    def test_the_planner_process_gets_the_turn_pinned_token(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _with_process_env(monkeypatch, _accounts(tmp_path, "company"))
        host = _Host()
        turn = _turn(tmp_path, {**FLOW_ENV, ACCOUNT_PIN_ENV: "personal"})
        with host._plan_prestart_stage(turn):
            pass
        assert host.launched[0]["env"][TOKEN_KEY] == "tok-personal"
        assert host.launched[0]["env"]["CLAUDE_ACCOUNT"] == "personal"


class TestFastAck:
    def test_the_haiku_process_gets_the_account_the_main_run_starts_on(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _with_process_env(monkeypatch, _accounts(tmp_path, "company"))
        app = SimpleNamespace(
            engine=SimpleNamespace(environment_policy=lambda: ClaudeEnvironmentPolicy("bot", None)),
            engine_invoker=SimpleNamespace(turn_account=lambda: "personal"),
        )
        assert fast_ack_environment(app)[TOKEN_KEY] == "tok-personal"  # type: ignore[arg-type]

    def test_without_rotation_the_shared_file_still_decides(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _with_process_env(monkeypatch, _accounts(tmp_path, "company"))
        app = SimpleNamespace(
            engine=SimpleNamespace(environment_policy=lambda: ClaudeEnvironmentPolicy("bot", None)),
            engine_invoker=DirectInvoker(SimpleNamespace(), SimpleNamespace()),  # type: ignore[arg-type]
        )
        assert fast_ack_environment(app)[TOKEN_KEY] == "tok-company"  # type: ignore[arg-type]


class TestRotatingRunner:
    def test_the_turn_starts_on_the_first_candidate(self, tmp_path: Path) -> None:
        t = _setup(tmp_path, [0])
        t.account_file.write_text("personal\n")
        assert t.fb.runner.turn_account() == "personal"

    def test_run_starts_on_the_pinned_account_even_if_the_file_moved(self, tmp_path: Path) -> None:
        t = _setup(tmp_path, [0])
        t.account_file.write_text("company\n")
        request = dataclasses.replace(_request(), engine_env={ACCOUNT_PIN_ENV: "personal"})
        t.fb.run(request)
        assert t.seen == ["personal"]

    def test_a_pin_naming_no_listed_account_is_ignored(self, tmp_path: Path) -> None:
        t = _setup(tmp_path, [0])
        request = dataclasses.replace(_request(), engine_env={ACCOUNT_PIN_ENV: "stranger"})
        t.fb.run(request)
        assert t.seen == ["company"]


class TestPipeline:
    def test_the_request_carries_the_account_the_invoker_starts_on(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response("답")], tmp_path=tmp_path)
        deps["runner"].turn_account = lambda: "personal"
        pipeline.handle(make_ctx())
        call: Any = deps["runner"].calls[0]
        assert call.engine_env[ACCOUNT_PIN_ENV] == "personal"

    def test_no_pin_without_rotation(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response("답")], tmp_path=tmp_path)
        pipeline.handle(make_ctx())
        assert ACCOUNT_PIN_ENV not in deps["runner"].calls[0].engine_env
