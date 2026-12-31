from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.engine.environment import (
    BASH_DEFAULT_TIMEOUT_CAP_SEC,
    TURN_WRAPUP_SEC,
    ClaudeEnvironmentPolicy,
    CodexEnvironmentPolicy,
    EngineEnvironmentPolicy,
    EngineEnvironmentPolicyRegistry,
    GeminiEnvironmentPolicy,
    create_environment_policy,
    registry,
    tcc_exempt_env,
    turn_budget_env,
)


def _rich_source_env() -> dict[str, str]:
    return {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": "en_US.UTF-8",
        "HOME": "/Users/someone",
        "SLACK_BOT_TOKEN": "xoxb-secret",
        "SLACK_APP_TOKEN": "xapp-secret",
        "ANTHROPIC_API_KEY": "sk-ant-api-secret",
        "ANTHROPIC_AUTH_TOKEN": "sk-ant-auth-secret",
        "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat-secret",
        "CODEX_HOME": "/Users/example/.codex",
    }


class TestCodexEnvironmentPolicy:
    def test_allowlist_excludes_slack_and_other_engine_credentials(self):
        policy = CodexEnvironmentPolicy(profile_name="examplebot", home_dir=Path("/bot/codex-home"))
        env = policy.build(_rich_source_env())

        assert "SLACK_BOT_TOKEN" not in env
        assert "SLACK_APP_TOKEN" not in env
        assert "ANTHROPIC_API_KEY" not in env
        assert "ANTHROPIC_AUTH_TOKEN" not in env
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in env

    def test_pins_codex_home_to_bot_specific_path_not_user_path(self):
        policy = CodexEnvironmentPolicy(profile_name="examplebot", home_dir=Path("/bot/codex-home"))
        env = policy.build(_rich_source_env())

        assert env["CODEX_HOME"] == "/bot/codex-home"
        assert env["CODEX_HOME"] != _rich_source_env()["CODEX_HOME"]

    def test_carries_bot_profile_name_for_downstream_scripts(self):
        policy = CodexEnvironmentPolicy(profile_name="examplebot", home_dir=None)
        env = policy.build(_rich_source_env())

        assert env["BOT_PROFILE"] == "examplebot"

    def test_carries_path_and_lang_from_source(self):
        policy = CodexEnvironmentPolicy(profile_name="examplebot", home_dir=None)
        env = policy.build(_rich_source_env())

        assert env["PATH"] == "/usr/local/bin:/usr/bin:/bin"
        assert env["LANG"] == "en_US.UTF-8"

    def test_defaults_path_and_lang_when_source_missing_them(self):
        policy = CodexEnvironmentPolicy(profile_name="examplebot", home_dir=None)
        env = policy.build({})

        assert env["PATH"] == "/usr/bin:/bin"
        assert env["LANG"] == "ko_KR.UTF-8"

    def test_omits_codex_home_when_profile_has_none(self):
        policy = CodexEnvironmentPolicy(profile_name="examplebot", home_dir=None)
        env = policy.build(_rich_source_env())

        assert "CODEX_HOME" not in env

    def test_pins_home_to_bot_home_not_just_codex_home(self):
        """Overriding only CODEX_HOME leaks the parent's HOME, which may point at another
        bot or a personal home.
        """
        source = dict(_rich_source_env())
        source["HOME"] = "/Users/other-bot-home"
        policy = CodexEnvironmentPolicy(profile_name="examplebot", home_dir=Path("/bot/codex-home"))

        env = policy.build(source)

        assert env["HOME"] == "/bot/codex-home"
        assert env["HOME"] != source["HOME"]

    def test_falls_back_to_source_home_when_profile_has_no_home_dir(self):
        policy = CodexEnvironmentPolicy(profile_name="examplebot", home_dir=None)
        env = policy.build(_rich_source_env())

        assert env["HOME"] == "/Users/someone"

    def test_does_not_mutate_source_env(self):
        source = _rich_source_env()
        snapshot = dict(source)
        policy = CodexEnvironmentPolicy(profile_name="examplebot", home_dir=Path("/bot/codex-home"))

        policy.build(source)

        assert source == snapshot


class TestGeminiEnvironmentPolicy:
    def test_allowlist_excludes_slack_and_other_engine_credentials(self):
        policy = GeminiEnvironmentPolicy(profile_name="examplebot", home_dir=Path("/bot/gemini-home"))
        env = policy.build(_rich_source_env())

        assert "SLACK_BOT_TOKEN" not in env
        assert "SLACK_APP_TOKEN" not in env
        assert "ANTHROPIC_API_KEY" not in env
        assert "ANTHROPIC_AUTH_TOKEN" not in env
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
        assert "CODEX_HOME" not in env

    def test_generic_secret_variables_never_reach_the_agent(self):
        """--dangerously-skip-permissions leaves the env as the only fence for secrets."""
        source = {
            **_rich_source_env(),
            "AWS_SECRET_ACCESS_KEY": "aws-secret",
            "GITHUB_TOKEN": "gh-secret",
            "OPENAI_API_KEY": "sk-secret",
            "DATABASE_PASSWORD": "db-secret",
        }
        policy = GeminiEnvironmentPolicy(profile_name="examplebot", home_dir=Path("/bot/gemini-home"))
        env = policy.build(source)

        assert not any("secret" in value for value in env.values())

    def test_pins_home_to_bot_specific_path_not_user_path(self):
        """agy has no dedicated relocation var, so isolation overwrites HOME itself."""
        policy = GeminiEnvironmentPolicy(profile_name="examplebot", home_dir=Path("/bot/gemini-home"))
        env = policy.build(_rich_source_env())

        assert env["HOME"] == "/bot/gemini-home"
        assert env["HOME"] != _rich_source_env()["HOME"]

    def test_pins_home_away_from_a_different_bots_home_in_source_env(self):
        source = dict(_rich_source_env())
        source["HOME"] = "/Users/other-bot-home"
        policy = GeminiEnvironmentPolicy(profile_name="examplebot", home_dir=Path("/bot/gemini-home"))

        env = policy.build(source)

        assert env["HOME"] == "/bot/gemini-home"
        assert env["HOME"] != source["HOME"]

    def test_carries_bot_profile_name_for_downstream_scripts(self):
        policy = GeminiEnvironmentPolicy(profile_name="examplebot", home_dir=None)
        env = policy.build(_rich_source_env())

        assert env["BOT_PROFILE"] == "examplebot"

    def test_defaults_path_and_lang_when_source_missing_them(self):
        policy = GeminiEnvironmentPolicy(profile_name="examplebot", home_dir=None)
        env = policy.build({})

        assert env["PATH"] == "/usr/bin:/bin"
        assert env["LANG"] == "ko_KR.UTF-8"

    def test_falls_back_to_source_home_when_profile_has_none(self):
        policy = GeminiEnvironmentPolicy(profile_name="examplebot", home_dir=None)
        env = policy.build(_rich_source_env())

        assert env["HOME"] == "/Users/someone"

    def test_does_not_mutate_source_env(self):
        source = _rich_source_env()
        snapshot = dict(source)
        policy = GeminiEnvironmentPolicy(profile_name="examplebot", home_dir=Path("/bot/gemini-home"))

        policy.build(source)

        assert source == snapshot


class TestClaudeEnvironmentPolicy:
    def test_strips_anthropic_api_key_and_auth_token(self):
        policy = ClaudeEnvironmentPolicy(profile_name="examplebot", home_dir=None)
        env = policy.build(_rich_source_env())

        assert "ANTHROPIC_API_KEY" not in env
        assert "ANTHROPIC_AUTH_TOKEN" not in env

    def test_allowlist_excludes_slack_and_other_engine_credentials(self):
        policy = ClaudeEnvironmentPolicy(profile_name="examplebot", home_dir=None)
        env = policy.build(_rich_source_env())

        assert "SLACK_BOT_TOKEN" not in env
        assert "SLACK_APP_TOKEN" not in env
        assert "CODEX_HOME" not in env

    def test_allowlist_excludes_other_claude_session_ipc_vars(self):
        """CLAUDE_CODE_MESSAGING_SOCKET/_TOKEN exist in the parent environment; leaking
        them could attach the bot to another session's IPC channel.
        """
        source = dict(_rich_source_env())
        source["CLAUDE_CODE_MESSAGING_SOCKET"] = "/tmp/claude-messaging.sock"
        source["CLAUDE_CODE_MESSAGING_TOKEN"] = "messaging-secret"
        source["CLAUDE_CODE_SESSION_ID"] = "other-session-id"
        policy = ClaudeEnvironmentPolicy(profile_name="examplebot", home_dir=None)

        env = policy.build(source)

        assert "CLAUDE_CODE_MESSAGING_SOCKET" not in env
        assert "CLAUDE_CODE_MESSAGING_TOKEN" not in env
        assert "CLAUDE_CODE_SESSION_ID" not in env

    def test_preserves_oauth_token_for_subscription_auth(self):
        policy = ClaudeEnvironmentPolicy(profile_name="examplebot", home_dir=None)
        env = policy.build(_rich_source_env())

        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat-secret"

    def test_carries_path_and_lang_from_source(self):
        policy = ClaudeEnvironmentPolicy(profile_name="examplebot", home_dir=None)
        env = policy.build(_rich_source_env())

        assert env["PATH"] == "/usr/local/bin:/usr/bin:/bin"
        assert env["LANG"] == "en_US.UTF-8"

    def test_defaults_path_and_lang_when_source_missing_them(self):
        policy = ClaudeEnvironmentPolicy(profile_name="examplebot", home_dir=None)
        env = policy.build({})

        assert env["PATH"] == "/usr/bin:/bin"
        assert env["LANG"] == "ko_KR.UTF-8"

    def test_omits_oauth_token_when_source_missing_it(self):
        policy = ClaudeEnvironmentPolicy(profile_name="examplebot", home_dir=None)
        env = policy.build({})

        assert "CLAUDE_CODE_OAUTH_TOKEN" not in env

    def test_carries_advisor_channel_vars_for_the_stop_hook(self):
        policy = ClaudeEnvironmentPolicy(profile_name="examplebot", home_dir=None)
        source = {
            **_rich_source_env(),
            "POST_CHANNEL": "C002",
            "ADVISOR_CHANNELS": "C001,C002",
            "TURN_TIER": "owner_trusted",
        }

        env = policy.build(source)

        assert env["POST_CHANNEL"] == "C002"
        assert env["ADVISOR_CHANNELS"] == "C001,C002"
        assert env["TURN_TIER"] == "owner_trusted"

    def test_carries_code_first_channel_vars_for_the_stop_hook(self):
        policy = ClaudeEnvironmentPolicy(profile_name="examplebot", home_dir=None)
        source = {**_rich_source_env(), "POST_CHANNEL": "C002", "CODE_FIRST_CHANNELS": "C002,C003"}

        env = policy.build(source)

        assert env["POST_CHANNEL"] == "C002"
        assert env["CODE_FIRST_CHANNELS"] == "C002,C003"

    def test_carries_bot_profile_name_for_downstream_scripts(self):
        policy = ClaudeEnvironmentPolicy(profile_name="examplebot", home_dir=None)
        env = policy.build(_rich_source_env())

        assert env["BOT_PROFILE"] == "examplebot"

    def test_does_not_mutate_source_env(self):
        source = _rich_source_env()
        snapshot = dict(source)
        policy = ClaudeEnvironmentPolicy(profile_name="examplebot", home_dir=None)

        policy.build(source)

        assert source == snapshot


class TestCreateEnvironmentPolicy:
    def test_selects_codex_policy_by_engine_name(self):
        policy = create_environment_policy("codex", profile_name="examplebot", home_dir=None)
        assert isinstance(policy, CodexEnvironmentPolicy)

    def test_selects_claude_policy_by_engine_name(self):
        policy = create_environment_policy("claude", profile_name="examplebot", home_dir=None)
        assert isinstance(policy, ClaudeEnvironmentPolicy)

    def test_selects_gemini_policy_by_engine_name(self):
        policy = create_environment_policy("gemini", profile_name="examplebot", home_dir=None)
        assert isinstance(policy, GeminiEnvironmentPolicy)

    def test_unknown_engine_name_raises(self):
        with pytest.raises(ConfigError):
            create_environment_policy("unknown", profile_name="examplebot", home_dir=None)

    def test_unknown_engine_name_lists_known_engines_in_error(self):
        with pytest.raises(ConfigError, match=r"codex.*claude|claude.*codex"):
            create_environment_policy("unknown", profile_name="examplebot", home_dir=None)


class _FakeEnvironmentPolicy(EngineEnvironmentPolicy):
    def _base_env(self, source_env):
        return {}


class TestEngineEnvironmentPolicyRegistry:
    """Tests touching the module-global registry must restore it with unregister() in a finally block,
    or the registration leaks into later tests.
    """

    def test_register_opens_up_a_new_engine_name(self):
        local_registry = EngineEnvironmentPolicyRegistry()
        local_registry.register("fake", _FakeEnvironmentPolicy)

        policy = local_registry.create("fake", profile_name="examplebot", home_dir=None)

        assert isinstance(policy, _FakeEnvironmentPolicy)

    def test_unregister_removes_a_previously_registered_name(self):
        local_registry = EngineEnvironmentPolicyRegistry()
        local_registry.register("fake", _FakeEnvironmentPolicy)

        local_registry.unregister("fake")

        with pytest.raises(ConfigError):
            local_registry.create("fake", profile_name="examplebot", home_dir=None)

    def test_unregister_unknown_name_is_a_no_op(self):
        local_registry = EngineEnvironmentPolicyRegistry()

        local_registry.unregister("never-registered")

    def test_known_names_lists_registered_engines_sorted(self):
        local_registry = EngineEnvironmentPolicyRegistry()
        local_registry.register("zeta", _FakeEnvironmentPolicy)
        local_registry.register("alpha", _FakeEnvironmentPolicy)

        assert local_registry.known_names() == ["alpha", "zeta"]

    def test_separate_registry_instances_do_not_share_registrations(self):
        """Sharing a class-level dict would make one instance's registrations visible to the others."""
        registry_a = EngineEnvironmentPolicyRegistry()
        registry_b = EngineEnvironmentPolicyRegistry()

        registry_a.register("fake", _FakeEnvironmentPolicy)

        assert "fake" not in registry_b.known_names()


class TestDefaultRegistryExtension:
    def test_registering_on_default_registry_makes_create_environment_policy_see_it(self):
        try:
            registry.register("fake", _FakeEnvironmentPolicy)
            policy = create_environment_policy("fake", profile_name="examplebot", home_dir=None)
            assert isinstance(policy, _FakeEnvironmentPolicy)
        finally:
            registry.unregister("fake")

        with pytest.raises(ConfigError):
            create_environment_policy("fake", profile_name="examplebot", home_dir=None)

    def test_previous_test_registration_did_not_leak_into_this_test(self):
        """Also assert known_names() lacks "fake" so contamination is detectable regardless of run order."""
        assert "fake" not in registry.known_names()
        assert {"codex", "claude", "gemini"}.issubset(set(registry.known_names()))


class TestClaudeAuthNeedsUser:
    """claude reports 'not logged in' unless USER is passed; PATH/LANG/HOME alone do
    not authenticate. SHELL, LOGNAME and TMPDIR are irrelevant.
    """

    def test_user_is_passed(self) -> None:
        policy = ClaudeEnvironmentPolicy(profile_name="봇A")
        env = policy.build({"PATH": "/bin", "USER": "someone"})
        assert env["USER"] == "someone"

    def test_no_key_created_without_user(self) -> None:
        policy = ClaudeEnvironmentPolicy(profile_name="봇A")
        env = policy.build({"PATH": "/bin"})
        assert "USER" not in env


class TestTurnBudgetEnv:
    """Env vars that hand the turn deadline to the child engine process.

    The Stop hook (finish_review.time_left) and the Bash PreToolUse guard
    (pretool.turn_budget) read TURN_DEADLINE_MONO first, else TURN_DEADLINE as
    an absolute epoch.
    """

    def test_the_deadline_clock_time_is_the_absolute_value_of_now_plus_the_limit(self) -> None:
        env = turn_budget_env(900.0, now_wall=1000.0, now_monotonic=50.0)
        assert env["TURN_DEADLINE"] == str(1000.0 + 900.0)
        assert env["TURN_DEADLINE_MONO"] == str(50.0 + 900.0)

    def test_the_names_it_builds_are_closing_cleanup_slack_and_bash_limit(self) -> None:
        env = turn_budget_env(60.0, now_wall=0.0, now_monotonic=0.0)
        assert set(env) == {
            "TURN_DEADLINE", "TURN_DEADLINE_MONO", "TURN_WRAPUP_SEC", "BASH_MAX_TIMEOUT_MS",
            "BASH_DEFAULT_TIMEOUT_MS",
        }

    def test_bash_upper_bound_is_restriction_minus_cleanup_margin_in_milliseconds(self) -> None:
        # max(timeout - 60, 60) * 1000.
        env = turn_budget_env(900.0, now_wall=0.0, now_monotonic=0.0)
        assert env["TURN_WRAPUP_SEC"] == str(TURN_WRAPUP_SEC) == "60"
        assert env["BASH_MAX_TIMEOUT_MS"] == "840000"

    def test_bash_upper_bound_does_not_drop_below_60_seconds_even_on_a_short_turn(self) -> None:
        env = turn_budget_env(30.0, now_wall=0.0, now_monotonic=0.0)
        assert env["BASH_MAX_TIMEOUT_MS"] == "60000"

    def test_bash_default_timeout_is_capped_well_below_a_long_turn(self) -> None:
        env = turn_budget_env(900.0, now_wall=0.0, now_monotonic=0.0)
        assert env["BASH_DEFAULT_TIMEOUT_MS"] == str(BASH_DEFAULT_TIMEOUT_CAP_SEC * 1000)
        assert int(env["BASH_DEFAULT_TIMEOUT_MS"]) < int(env["BASH_MAX_TIMEOUT_MS"])

    def test_bash_default_timeout_never_exceeds_the_bash_ceiling(self) -> None:
        env = turn_budget_env(100.0, now_wall=0.0, now_monotonic=0.0)
        assert env["BASH_DEFAULT_TIMEOUT_MS"] == env["BASH_MAX_TIMEOUT_MS"] == "60000"

    def test_a_default_call_fits_the_turn_for_most_of_a_typical_turn(self) -> None:
        # The default must not equal the whole usable budget, or every call
        # after the first would need a PreToolUse rewrite.
        env = turn_budget_env(420.0, now_wall=0.0, now_monotonic=0.0)
        assert int(env["BASH_DEFAULT_TIMEOUT_MS"]) <= int(env["BASH_MAX_TIMEOUT_MS"]) // 2

    def test_the_cleanup_margin_equals_the_pretooluse_guard_default(self) -> None:
        from slack_cli_agent.guard.pretool.turn_budget import DEFAULT_WRAPUP_SEC
        assert TURN_WRAPUP_SEC == DEFAULT_WRAPUP_SEC

    def test_value_is_a_string_time_left_can_read(self) -> None:
        # hooks read it back via float(env[...]), so it must round-trip.
        env = turn_budget_env(123.5, now_wall=10.0, now_monotonic=5.0)
        assert float(env["TURN_DEADLINE"]) == 133.5
        assert float(env["TURN_DEADLINE_MONO"]) == 128.5

    def test_claude_allowlist_passed_to_child_as_is(self) -> None:
        """The generated deadline must pass the ClaudeEnvironmentPolicy allowlist, or the child never sees it."""
        budget = turn_budget_env(900.0, now_wall=1000.0, now_monotonic=50.0)
        policy = ClaudeEnvironmentPolicy(profile_name="봇A")
        env = policy.build({"PATH": "/bin", **budget})
        assert env["TURN_DEADLINE"] == budget["TURN_DEADLINE"]
        assert env["TURN_DEADLINE_MONO"] == budget["TURN_DEADLINE_MONO"]
        assert env["TURN_WRAPUP_SEC"] == budget["TURN_WRAPUP_SEC"]
        assert env["BASH_MAX_TIMEOUT_MS"] == budget["BASH_MAX_TIMEOUT_MS"]


def test_tcc_exempt_env_passes_the_claude_allowlist() -> None:
    env = tcc_exempt_env(["/dummy/a", "/dummy/b"])
    assert env == {"SCA_TCC_EXEMPT_PATHS": os.pathsep.join(["/dummy/a", "/dummy/b"])}
    assert ClaudeEnvironmentPolicy(profile_name="botx").build({"PATH": "/bin", **env}).get(
        "SCA_TCC_EXEMPT_PATHS") == env["SCA_TCC_EXEMPT_PATHS"]
    assert tcc_exempt_env([]) == {}


_NON_INTERACTIVE = {"GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1", "CI": "1"}


class TestNonInteractiveEnv:
    """Fixed values for all three engines so git/gh never block waiting for input;
    they override whatever the parent environment has.
    """

    @pytest.mark.parametrize(
        "policy_cls", [ClaudeEnvironmentPolicy, CodexEnvironmentPolicy, GeminiEnvironmentPolicy],
    )
    def test_all_three_engines_pass_noninteractive_value(self, policy_cls) -> None:
        env = policy_cls(profile_name="봇A").build({"PATH": "/bin"})
        assert {k: env[k] for k in _NON_INTERACTIVE} == _NON_INTERACTIVE

    @pytest.mark.parametrize(
        "policy_cls", [ClaudeEnvironmentPolicy, CodexEnvironmentPolicy, GeminiEnvironmentPolicy],
    )
    def test_overwrites_interactive_value_of_parent_environment(self, policy_cls) -> None:
        source = {"PATH": "/bin", "GIT_TERMINAL_PROMPT": "1", "GH_PROMPT_DISABLED": "", "CI": "0"}
        env = policy_cls(profile_name="봇A").build(source)
        assert {k: env[k] for k in _NON_INTERACTIVE} == _NON_INTERACTIVE

    def test_claude_web_waits_default_to_10_seconds(self) -> None:
        env = ClaudeEnvironmentPolicy(profile_name="봇A").build({"PATH": "/bin"})
        assert env["MCP_TOOL_TIMEOUT"] == "10000"
        assert env["CLAUDE_CODE_WEBFETCH_DEADLINE_MS"] == "10000"
        assert env["CLAUDE_CODE_WEBFETCH_SILENCE_MS"] == "10000"

    def test_claude_webfetch_limits_use_parent_value_if_present(self) -> None:
        env = ClaudeEnvironmentPolicy(profile_name="봇A").build(
            {"PATH": "/bin", "CLAUDE_CODE_WEBFETCH_DEADLINE_MS": "20000",
             "CLAUDE_CODE_WEBFETCH_SILENCE_MS": "5000"})
        assert env["CLAUDE_CODE_WEBFETCH_DEADLINE_MS"] == "20000"
        assert env["CLAUDE_CODE_WEBFETCH_SILENCE_MS"] == "5000"

    def test_claude_mcp_tool_upper_bound_uses_parent_value_if_present(self) -> None:
        env = ClaudeEnvironmentPolicy(profile_name="봇A").build(
            {"PATH": "/bin", "MCP_TOOL_TIMEOUT": "120000"})
        assert env["MCP_TOOL_TIMEOUT"] == "120000"

    def test_non_interactive_value_does_not_shake_credential_exclusion(self) -> None:
        env = ClaudeEnvironmentPolicy(profile_name="봇A").build(_rich_source_env())
        assert "SLACK_BOT_TOKEN" not in env
        assert "ANTHROPIC_API_KEY" not in env


class TestBotTmp:

    def _policy(self, cls, tmp_path):
        policy = cls(profile_name="봇A")
        policy.tmp_dir = tmp_path / "tmp"
        return policy

    def test_claude_gets_both_vars_and_dir_is_made(self, tmp_path):
        env = self._policy(ClaudeEnvironmentPolicy, tmp_path).build({"PATH": "/bin", "TMPDIR": "/tmp"})
        assert env["TMPDIR"] == str(tmp_path / "tmp")
        assert env["CLAUDE_CODE_TMPDIR"] == str(tmp_path / "tmp")
        assert (tmp_path / "tmp").is_dir()

    @pytest.mark.parametrize("cls", [CodexEnvironmentPolicy, GeminiEnvironmentPolicy])
    def test_codex_gemini_get_tmpdir_only(self, cls, tmp_path):
        env = self._policy(cls, tmp_path).build({"PATH": "/bin"})
        assert env["TMPDIR"] == str(tmp_path / "tmp")
        assert "CLAUDE_CODE_TMPDIR" not in env

    def test_unset_leaves_parent_tmpdir_alone(self):
        env = ClaudeEnvironmentPolicy(profile_name="봇A").build({"PATH": "/bin", "TMPDIR": "/x"})
        assert "CLAUDE_CODE_TMPDIR" not in env
        assert "TMPDIR" not in env

    def test_alias_cannot_override(self, tmp_path):
        env = self._policy(ClaudeEnvironmentPolicy, tmp_path).build({
            "PATH": "/bin", "TURN_ID": "C1:1.2",
            "SCA_TURN_ID_ALIASES": "TMPDIR,CLAUDE_CODE_TMPDIR",
        })
        assert env["TMPDIR"] == str(tmp_path / "tmp")
        assert env["CLAUDE_CODE_TMPDIR"] == str(tmp_path / "tmp")

    def test_factory_sets_tmp_dir(self, tmp_path):
        from slack_cli_agent.engine.environment import create_environment_policy
        policy = create_environment_policy("claude", "봇A", None, tmp_dir=tmp_path / "t")
        assert policy.build({"PATH": "/bin"})["TMPDIR"] == str(tmp_path / "t")


class TestBotCliOnPath:
    """Worker prompts and guards name `slack-cli-agent`, so a turn's PATH has to resolve it."""

    CLASSES = (ClaudeEnvironmentPolicy, CodexEnvironmentPolicy, GeminiEnvironmentPolicy)

    def _install(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "venv") -> Path:
        bin_dir = tmp_path / name / "bin"
        bin_dir.mkdir(parents=True)
        for entry in ("python", "pip", "slack-cli-agent"):
            (bin_dir / entry).write_text("#!/bin/sh\n")
            (bin_dir / entry).chmod(0o755)
        monkeypatch.setattr(sys, "executable", str(bin_dir / "python"))
        return bin_dir

    def _build(self, cls: type[EngineEnvironmentPolicy], tmp_path: Path) -> dict[str, str]:
        policy = cls(profile_name="봇A")
        policy.tmp_dir = tmp_path / "state" / "tmp"
        return policy.build({"PATH": "/nowhere"})

    @pytest.mark.parametrize("cls", CLASSES)
    def test_cli_resolves_without_exposing_its_neighbours(self, cls, tmp_path, monkeypatch):
        installed = self._install(tmp_path, monkeypatch)
        env = self._build(cls, tmp_path)
        found = shutil.which("slack-cli-agent", path=env["PATH"])
        assert found is not None
        assert Path(found).resolve() == (installed / "slack-cli-agent").resolve()
        assert shutil.which("pip", path=env["PATH"]) is None
        assert env["PATH"].endswith(os.pathsep + "/nowhere")

    def test_link_follows_a_moved_install(self, tmp_path, monkeypatch):
        self._install(tmp_path, monkeypatch, "old")
        self._build(ClaudeEnvironmentPolicy, tmp_path)
        moved = self._install(tmp_path, monkeypatch, "new")
        env = self._build(ClaudeEnvironmentPolicy, tmp_path)
        found = shutil.which("slack-cli-agent", path=env["PATH"])
        assert found is not None
        assert Path(found).resolve() == (moved / "slack-cli-agent").resolve()

    def test_path_is_untouched_without_a_console_script(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sys, "executable", str(tmp_path / "python"))
        assert self._build(ClaudeEnvironmentPolicy, tmp_path)["PATH"] == "/nowhere"


@pytest.mark.parametrize("cls", [ClaudeEnvironmentPolicy, CodexEnvironmentPolicy, GeminiEnvironmentPolicy])
class TestHomeToolsOnPath:
    """rustup installs cargo under the user's home, which the launchd PATH leaves out."""

    @staticmethod
    def _install(folder: Path) -> Path:
        folder.mkdir(parents=True)
        tool = folder / "cargo"
        tool.write_text("")
        tool.chmod(0o755)
        return tool

    def test_cargo_resolves_when_rustup_is_installed(self, cls, tmp_path):
        tool = self._install(tmp_path / "home" / ".cargo" / "bin")
        policy = cls(profile_name="봇A", home_dir=tmp_path / "bot-home" if cls.HOME_ENV_VAR else None)
        env = policy.build({"PATH": "/nowhere", "HOME": str(tmp_path / "home")})
        assert shutil.which("cargo", path=env["PATH"]) == str(tool)

    def test_a_tool_already_on_path_keeps_priority(self, cls, tmp_path):
        self._install(tmp_path / "home" / ".cargo" / "bin")
        first = self._install(tmp_path / "system")
        env = cls(profile_name="봇A").build({"PATH": str(first.parent), "HOME": str(tmp_path / "home")})
        assert shutil.which("cargo", path=env["PATH"]) == str(first)

    @pytest.mark.parametrize("home", ["", "home"])
    def test_path_is_untouched_without_the_folder(self, cls, home, tmp_path):
        source = {"PATH": "/nowhere", "HOME": str(tmp_path / home) if home else ""}
        assert cls(profile_name="봇A").build(source)["PATH"] == "/nowhere"

    def test_folder_is_not_added_twice(self, cls, tmp_path):
        folder = self._install(tmp_path / "home" / ".cargo" / "bin").parent
        source = {"PATH": f"{folder}:/nowhere", "HOME": str(tmp_path / "home")}
        assert cls(profile_name="봇A").build(source)["PATH"] == source["PATH"]


class TestPruneBotTmp:
    def _age(self, path, days, now):
        t = now - days * 86400
        os.utime(path, (t, t))

    def test_prunes_old_files_and_empty_dirs_keeps_new(self, tmp_path):
        import time

        from slack_cli_agent.engine.environment import prune_bot_tmp
        now = time.time()
        old = tmp_path / "a" / "b" / "old.txt"
        old.parent.mkdir(parents=True)
        old.write_text("x")
        new = tmp_path / "c" / "new.txt"
        new.parent.mkdir()
        new.write_text("y")
        for p in (old, old.parent, old.parent.parent):
            self._age(p, 9, now)
        assert prune_bot_tmp(tmp_path, now=now) is True
        assert not (tmp_path / "a").exists()
        assert new.exists()
        assert (tmp_path / ".last-prune").exists()

    def test_pytest_trees_expire_after_a_day_other_files_after_a_week(self, tmp_path):
        import time

        from slack_cli_agent.engine.environment import prune_bot_tmp
        now = time.time()
        stale_run = tmp_path / "pytest-of-someone" / "pytest-1" / "case" / "f.txt"
        stale_run.parent.mkdir(parents=True)
        stale_run.write_text("x")
        fresh_run = tmp_path / "pytest-of-someone" / "pytest-2" / "f.txt"
        fresh_run.parent.mkdir(parents=True)
        fresh_run.write_text("y")
        other = tmp_path / "other" / "f.txt"
        other.parent.mkdir()
        other.write_text("z")
        for p in (stale_run, stale_run.parent, stale_run.parent.parent):
            self._age(p, 2, now)
        self._age(other, 2, now)
        self._age(other.parent, 2, now)
        assert prune_bot_tmp(tmp_path, now=now) is True
        assert not stale_run.parent.parent.exists()
        assert fresh_run.exists()
        assert other.exists()

    def test_runs_once_a_day(self, tmp_path):
        import time

        from slack_cli_agent.engine.environment import prune_bot_tmp
        now = time.time()
        assert prune_bot_tmp(tmp_path, now=now) is True
        old = tmp_path / "old.txt"
        old.write_text("x")
        self._age(old, 9, now)
        assert prune_bot_tmp(tmp_path, now=now + 3600) is False
        assert old.exists()
        assert prune_bot_tmp(tmp_path, now=now + 25 * 3600) is True
        assert not old.exists()

    def test_failure_does_not_raise(self, tmp_path):
        from slack_cli_agent.engine.environment import prune_bot_tmp
        assert prune_bot_tmp(tmp_path / "missing" / "x") is False

    def test_build_survives_unwritable_tmp(self, tmp_path):
        blocker = tmp_path / "file"
        blocker.write_text("")
        policy = ClaudeEnvironmentPolicy(profile_name="봇A")
        policy.tmp_dir = blocker / "tmp"
        assert policy.build({"PATH": "/bin"})["TMPDIR"] == str(blocker / "tmp")


def test_claude_policy_passes_the_owner_turn_marker_through() -> None:
    policy = ClaudeEnvironmentPolicy(profile_name="examplebot", home_dir=None)
    env = policy.build({**_rich_source_env(), "TURN_ID": "C1:1.2", "SCA_OWNER_TURN": "C1:1.2"})
    assert env["SCA_OWNER_TURN"] == "C1:1.2"
    assert "SCA_OWNER_TURN" not in policy.build(_rich_source_env())


def test_claude_policy_passes_the_profile_edit_marker_through() -> None:
    policy = ClaudeEnvironmentPolicy(profile_name="examplebot", home_dir=None)
    env = policy.build({**_rich_source_env(), "SCA_PROFILE_EDIT_TURN": "C1:1.2"})
    assert env["SCA_PROFILE_EDIT_TURN"] == "C1:1.2"


class TestSearchToolsUseTheConfiguredRipgrep:
    """The ripgrep built into Claude Code skips RIPGREP_CONFIG_PATH, so Glob and Grep would walk every vendored tree."""

    def test_an_installed_ripgrep_replaces_the_built_in_one(self, tmp_path: Path) -> None:
        ripgrep = tmp_path / "rg"
        ripgrep.write_text("#!/bin/sh\n", encoding="utf-8")
        ripgrep.chmod(0o755)
        env = ClaudeEnvironmentPolicy(profile_name="봇A").build({"PATH": str(tmp_path)})
        assert env["USE_BUILTIN_RIPGREP"] == "0"

    def test_without_one_the_built_in_stays(self, tmp_path: Path) -> None:
        env = ClaudeEnvironmentPolicy(profile_name="봇A").build({"PATH": str(tmp_path)})
        assert "USE_BUILTIN_RIPGREP" not in env
