"""Helper scripts and MCP servers receive the turn identifier.

Wrappers that read the legacy variable name would record an empty value if only
TURN_ID is passed. Codex does not pass the parent environment to MCP servers,
and a turn switched to the fallback engine loses the whole turn environment.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from slack_cli_agent.config.profile import McpServerSpec
from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.engine.environment import (
    TURN_ID_ALIASES_ENV,
    ClaudeEnvironmentPolicy,
    CodexEnvironmentPolicy,
    GeminiEnvironmentPolicy,
)

_policies = (ClaudeEnvironmentPolicy, CodexEnvironmentPolicy, GeminiEnvironmentPolicy)


class TestWrapperAlias:
    @pytest.mark.parametrize("policy", _policies, ids=lambda p: p.__name__)
    def test_the_turn_identifier_is_also_passed_under_the_alias_name(self, policy) -> None:
        env = policy("test").build({
            "PATH": "/bin", "TURN_ID": "C1:5.0", TURN_ID_ALIASES_ENV: "EXAMPLEBOT_TURN",
        })
        assert env["TURN_ID"] == "C1:5.0"
        assert env["EXAMPLEBOT_TURN"] == "C1:5.0"

    @pytest.mark.parametrize("policy", _policies, ids=lambda p: p.__name__)
    def test_no_turn_identifier_means_no_alias_either(self, policy) -> None:
        env = policy("test").build({"PATH": "/bin", TURN_ID_ALIASES_ENV: "EXAMPLEBOT_TURN"})
        assert "EXAMPLEBOT_TURN" not in env

    @pytest.mark.parametrize("policy", _policies, ids=lambda p: p.__name__)
    def test_ignores_alias_overriding_default_variable(self, policy) -> None:
        env = policy("test").build({
            "PATH": "/bin", "HOME": "/h", "TURN_ID": "C1:5.0",
            TURN_ID_ALIASES_ENV: "PATH, HOME,BOT_PROFILE,bad-name,OK_TURN",
        })
        assert env["PATH"] == "/bin"
        assert env["BOT_PROFILE"] == "test"
        assert "bad-name" not in env
        assert env["OK_TURN"] == "C1:5.0"

    def test_an_alias_does_not_overwrite_a_guard_variable_filled_by_the_policy(self) -> None:
        names = "SCA_VERIFY_NESTED,TURN_DEADLINE_MONO,CI,POST_CHANNEL,MCP_TOOL_TIMEOUT,OK_TURN"
        env = ClaudeEnvironmentPolicy("test").build({
            "PATH": "/bin", "TURN_ID": "C1:5.0", "TURN_DEADLINE_MONO": "123.5",
            "POST_CHANNEL": "C9", TURN_ID_ALIASES_ENV: names,
        })
        assert "SCA_VERIFY_NESTED" not in env
        assert env["TURN_DEADLINE_MONO"] == "123.5"
        assert env["CI"] == "1"
        assert env["POST_CHANNEL"] == "C9"
        assert env["MCP_TOOL_TIMEOUT"] != "C1:5.0"
        assert env["OK_TURN"] == "C1:5.0"

    @pytest.mark.parametrize("policy", (CodexEnvironmentPolicy, GeminiEnvironmentPolicy),
                             ids=lambda p: p.__name__)
    def test_other_engines_also_do_not_make_the_guard_variable_name_an_alias(self, policy) -> None:
        env = policy("test").build({
            "PATH": "/bin", "TURN_ID": "C1:5.0",
            TURN_ID_ALIASES_ENV: "CI,SCA_VERIFY_NESTED,GIT_TERMINAL_PROMPT,OK_TURN",
        })
        assert env["CI"] == "1"
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        assert "SCA_VERIFY_NESTED" not in env
        assert env["OK_TURN"] == "C1:5.0"

    def test_the_alias_list_variable_itself_is_not_passed_to_the_child(self) -> None:
        for policy in _policies:
            env = policy("test").build({"TURN_ID": "C1:5.0", TURN_ID_ALIASES_ENV: "X_TURN"})
            assert TURN_ID_ALIASES_ENV not in env, policy.__name__


class TestMcpTurnKey:
    def _spec(self) -> McpServerSpec:
        return McpServerSpec.from_dict(
            "metabase", {"command": "서버", "turn_env": {"EXAMPLEBOT_TURN": "turn_id"}}
        )

    def test_puts_turn_identifier_in_server_env(self) -> None:
        assert self._spec().turn_env_for(
            can_act=False, turn_context={"turn_id": "C1:5.0"}
        ) == {"EXAMPLEBOT_TURN": "C1:5.0"}

    def test_blank_turn_identifier_is_dropped(self) -> None:
        assert self._spec().turn_env_for(can_act=True, turn_context={}) == {}

    def test_an_unknown_key_is_still_blocked(self) -> None:
        with pytest.raises(ConfigError):
            McpServerSpec.from_dict("x", {"command": "서버", "turn_env": {"A": "turn"}})


def test_pipeline_carries_turn_identifier_in_mcp_context(tmp_path: Path) -> None:
    from pipeline_builders import build_pipeline, make_ctx, ok_response

    pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
    context = make_ctx(channel="C1")
    pipeline.handle(context)

    request = deps["runner"].calls[0]
    assert request.turn_context["turn_id"] == f"C1:{context.ts}"
    assert request.turn_context["channel"] == "C1"


def test_secondary_engine_switch_turn_keeps_turn_environment(tmp_path: Path) -> None:
    from test_engine import TestFallbackEngine, request

    fallback, _primary, secondary, switcher = TestFallbackEngine()._fallback(tmp_path)
    switcher.begin_switch("weekly limit", engine_name="codex")
    switcher.approve()

    fallback.run(request(
        engine_env={"TURN_ID": "C1:5.0", "POST_CHANNEL": "C1"},
        turn_context={"channel": "C1", "turn_id": "C1:5.0"},
    ))

    built = secondary.built[-1]
    assert built.engine_env["TURN_ID"] == "C1:5.0"
    assert built.turn_context["turn_id"] == "C1:5.0"


class TestTurnKeyOfOutOfTurnCalls:
    """Watch, review and learning calls invoke the engine without the pipeline's TURN_ID. The original bot passed
    EXAMPLEBOT_TURN=unknown for such calls to tell them from a human terminal call.
    """

    def _run(self, tmp_path: Path, req):
        from test_engine import SETTINGS, FakeCompleted, RecordingEngine, claude_profile

        from slack_cli_agent.engine.runner import EngineRunner

        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        envs: list = []

        def fake_subprocess(cmd, cwd, timeout, env=None):
            envs.append(env)
            return FakeCompleted(stdout="답변", returncode=0)

        EngineRunner(
            SETTINGS, subprocess_runner=fake_subprocess,
            environment_policy=ClaudeEnvironmentPolicy("test"),
            source_env={"PATH": "/bin", TURN_ID_ALIASES_ENV: "EXAMPLEBOT_TURN"},
        ).run(engine, req)
        return engine.built[-1], envs[0]

    def test_uses_request_identifier_as_turn_key(self, tmp_path: Path) -> None:
        from test_engine import request

        built, env = self._run(tmp_path, request(request_id="watch-7-3"))
        assert env["TURN_ID"] == "watch-7-3"
        assert env["EXAMPLEBOT_TURN"] == "watch-7-3"
        assert built.turn_context["turn_id"] == "watch-7-3"

    def test_unknown_without_identifier_too(self, tmp_path: Path) -> None:
        from test_engine import request

        built, env = self._run(tmp_path, request())
        assert env["TURN_ID"] == "unknown"
        assert built.turn_context["turn_id"] == "unknown"

    def test_does_not_change_the_turn_key_given_by_the_caller(self, tmp_path: Path) -> None:
        from test_engine import request

        built, env = self._run(tmp_path, request(
            request_id="r1", engine_env={"TURN_ID": "C1:5.0"},
            turn_context={"channel": "C1", "turn_id": "C1:5.0"},
        ))
        assert env["TURN_ID"] == "C1:5.0"
        assert built.turn_context == {"channel": "C1", "turn_id": "C1:5.0"}
