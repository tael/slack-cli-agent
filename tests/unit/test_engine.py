"""Engine layer: interface, registry, adapters, switching, running."""

from __future__ import annotations

import dataclasses
import json
import subprocess
import time
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from engine_support import named

from slack_cli_agent.auth.policy import DEFAULT_EFFORT, EFFORT_LEVELS
from slack_cli_agent.auth.principal import TrustLevel
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.engine.base import (
    UNTRUSTED_INPUT_MARK,
    CallOrigin,
    ElapsedSource,
    Engine,
    EngineRequest,
    EngineResponse,
    FailureDetail,
    Usage,
    UsageLimit,
    equivalent_values,
    normalize_effort,
)
from slack_cli_agent.engine.capability import InstructionBoundary, ToolRestriction
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.environment import EngineEnvironmentPolicy
from slack_cli_agent.engine.gemini import GeminiEngine
from slack_cli_agent.engine.registry import EngineRegistry
from slack_cli_agent.engine.runner import EngineRunner, FallbackEngine
from slack_cli_agent.engine.switcher import EngineSwitcher
from slack_cli_agent.engine.tool_selection import ToolSelection

SETTINGS = RuntimeSettings()


def profile_with(
    primary: dict,
    fallback: dict | None = None,
    tmp_path: Path | None = None,
    mcp_servers: dict[str, Any] | None = None,
) -> Profile:
    data: dict[str, Any] = {
        "name": "example",
        "primary_engine": primary,
        "owner_user_id": "U1",
        "troubleshoot_channel": "C1",
    }
    if mcp_servers:
        data["mcp_servers"] = mcp_servers
    if fallback:
        data["fallback_engine"] = fallback
    if tmp_path is not None:
        data["state_dir"] = str(tmp_path / "state")
    return Profile.from_dict(data)


def claude_profile(tmp_path: Path, **extra: Any) -> Profile:
    primary = {"type": "claude", "binary": "claude", "model": "claude-sonnet-5", **extra}
    return profile_with(primary, tmp_path=tmp_path)


def gemini_profile(tmp_path: Path, **extra: Any) -> Profile:
    primary = {"type": "gemini", "binary": "agy", "model": "gemini-3.8-flash", **extra}
    return profile_with(primary, tmp_path=tmp_path)


def request(**overrides: Any) -> EngineRequest:
    base: dict[str, Any] = {
        "prompt": "안녕",
        "system_prompt": "시스템 지침",
        "session_id": "11111111-1111-1111-1111-111111111111",
        "resume": False,
        "model": "claude-sonnet-5",
        "effort": "medium",
        "workdir": Path("/tmp/work"),
        "readable_dirs": (Path("/tmp/a"), Path("/tmp/b")),
        "tools": ToolSelection.allow(["Read", "Grep"]),
        "trust_level": TrustLevel.GENERAL,
    }
    base.update(overrides)
    return EngineRequest(**base)


class FakeCompleted:
    def __init__(self, stdout: str = "", stderr: str = "", returncode: int = 0) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode




class TestUsage:
    def test_full_fields_with_unique_key_map_leave_no_verdict_impossible(self) -> None:
        key_map = {
            "input_tokens": "input_tokens", "output_tokens": "output_tokens",
            "cache_creation_tokens": "cache_creation_input_tokens",
            "cache_read_tokens": "cache_read_input_tokens",
        }
        usage = Usage.from_native({
            "input_tokens": 10, "output_tokens": 20,
            "cache_creation_input_tokens": 3, "cache_read_input_tokens": 4,
        }, key_map)
        assert usage == Usage(input_tokens=10, output_tokens=20,
                              cache_creation_tokens=3, cache_read_tokens=4)

    def test_numbers_are_all_0_if_not_dict(self) -> None:
        key_map = {"input_tokens": "in"}
        assert equivalent_values(Usage.from_native(None, key_map), Usage())
        assert equivalent_values(
            Usage.from_native("문자열", key_map),  # type: ignore[arg-type]
            Usage(),
        )

    def test_an_omitted_key_is_filled_with_0(self) -> None:
        key_map = {"input_tokens": "input_tokens"}
        usage = Usage.from_native({"input_tokens": 5}, key_map)
        assert usage.output_tokens == 0

    def test_marks_all_four_items_unjudgeable_if_not_dict(self) -> None:
        """A value that could not be read must stay distinct from a value that was zero."""
        expected = frozenset(
            {"input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens"}
        )
        assert Usage.from_native(None, {"input_tokens": "in"}).unavailable == expected
        assert Usage.from_native(
            "문자열",  # type: ignore[arg-type]
            {"input_tokens": "in"},
        ).unavailable == expected

    def test_different_unavailable_fails_the_equivalence_comparison(self) -> None:
        """unavailable must join equality, or no test can see the difference."""
        a = Usage(input_tokens=1)
        b = Usage(input_tokens=1, unavailable=frozenset({"output_tokens"}))
        assert a != b

    def test_equal_unavailable_is_equivalent(self) -> None:
        a = Usage(input_tokens=1, unavailable=frozenset({"output_tokens"}))
        b = Usage(input_tokens=1, unavailable=frozenset({"output_tokens"}))
        assert a == b

    def test_equivalent_values_ignores_unavailable_and_compares_numbers_only(self) -> None:
        a = Usage(input_tokens=1, unavailable=frozenset({"output_tokens"}))
        b = Usage(input_tokens=1)
        assert a != b
        assert equivalent_values(a, b)

    @pytest.mark.parametrize(
        "field_name", ["input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens"],
    )
    def test_equivalent_values_false_when_numbers_differ(self, field_name: str) -> None:
        """Comparing only some fields would hide a mapping error in the skipped one."""
        value: dict[str, Any] = {field_name: 1}
        assert not equivalent_values(Usage(**value), Usage())

    def test_translates_to_common_vocabulary_with_unique_key_map(self) -> None:
        key_map = {
            "input_tokens": "in", "output_tokens": "out",
            "cache_read_tokens": "cached", "cache_creation_tokens": "written",
        }
        usage = Usage.from_native({"in": 3, "out": 4, "cached": 5, "written": 6}, key_map)
        assert usage == Usage(input_tokens=3, output_tokens=4, cache_creation_tokens=6, cache_read_tokens=5)
        assert usage.unavailable == frozenset()

    def test_common_field_absent_from_key_map_is_undeterminable(self) -> None:
        """Some agents report no matching metric at all (e.g. agy has no cache_creation)."""
        key_map = {"input_tokens": "in", "output_tokens": "out"}
        usage = Usage.from_native({"in": 3, "out": 4}, key_map)
        assert usage.cache_creation_tokens == 0
        assert usage.cache_read_tokens == 0
        assert usage.unavailable == frozenset({"cache_creation_tokens", "cache_read_tokens"})

    def test_in_key_map_but_absent_from_actual_data_is_undeterminable(self) -> None:
        key_map = {"input_tokens": "in", "cache_read_tokens": "cached"}
        usage = Usage.from_native({"in": 3}, key_map)
        assert usage.unavailable == frozenset({"output_tokens", "cache_creation_tokens", "cache_read_tokens"})

    def test_from_native_with_non_dict_value_is_all_undeterminable(self) -> None:
        usage = Usage.from_native(None, {"input_tokens": "in"})
        assert equivalent_values(usage, Usage())
        assert usage.unavailable == frozenset(
            {"input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens"}
        )


class TestEngineRequestResponse:
    def test_request_is_immutable(self) -> None:
        req = request()
        with pytest.raises(dataclasses.FrozenInstanceError):
            req.prompt = "다른 말"  # type: ignore[misc]

    def test_response_is_immutable_and_has_defaults(self) -> None:
        resp = EngineResponse(
            ok=True, body="답", session_id="s", model_actual="m",
            elapsed=1.0, turns=1, usage=None,
        )
        assert resp.raw == {}
        assert resp.failure_reason is None
        assert resp.elapsed_source == ElapsedSource.UNKNOWN




class TestEngineABC:
    def test_it_cannot_be_instantiated_directly(self) -> None:
        with pytest.raises(TypeError):
            Engine(profile=None, settings=SETTINGS)  # type: ignore[abstract, arg-type]

    def test_default_method_returns_blank_value(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        assert engine.session_id_from(EngineResponse(
            ok=True, body="", session_id=None, model_actual=None,
            elapsed=0, turns=None, usage=None,
        )) is None
        assert engine.readable_paths_note((Path("/x"),)) == ""

    def test_per_turn_instruction_hook_is_not_in_base_class(self) -> None:
        """Resume turns resend directives through system_prompt; a hook would carry the same value twice."""
        assert not hasattr(Engine, "directives_for_turn")
        assert not hasattr(FallbackEngine, "directives_for_turn")


class TestEffortNormalization:
    """Callers speak one EFFORT_LEVELS vocabulary; each engine accepts a different range.

    Normalizing in one place keeps a profile value from meaning different things per engine.
    """

    def test_an_accepted_value_goes_through_as_is(self) -> None:
        assert normalize_effort("high", ("low", "medium", "high")) == "high"

    def test_empty_value_is_default(self) -> None:
        assert normalize_effort("", EFFORT_LEVELS) == DEFAULT_EFFORT

    def test_value_not_in_ladder_is_default(self) -> None:
        assert normalize_effort("고유-effort-값", EFFORT_LEVELS) == DEFAULT_EFFORT

    def test_an_upper_value_it_cannot_accept_becomes_the_highest_of_the_accepted(self) -> None:
        """Falling back to the default would run shallower than the channel asked."""
        assert normalize_effort("max", ("low", "medium", "high")) == "high"
        assert normalize_effort("xhigh", ("low", "medium", "high")) == "high"

    def test_a_lower_value_it_cannot_accept_becomes_the_lowest_of_the_accepted(self) -> None:
        assert normalize_effort("low", ("high", "max")) == "high"

    def test_engine_not_accepting_default_value_also_follows_ladder(self) -> None:
        assert normalize_effort("", ("low", "high")) == "low"


class TestEngineRegistry:
    def test_the_registered_engine_is_built_by_name(self, tmp_path: Path) -> None:
        registry = EngineRegistry()
        registry.register(ClaudeEngine)
        profile = claude_profile(tmp_path)
        engine = registry.create("claude", profile, SETTINGS)
        assert isinstance(engine, ClaudeEngine)

    def test_an_unregistered_name_is_a_config_error(self, tmp_path: Path) -> None:
        registry = EngineRegistry()
        profile = claude_profile(tmp_path)
        with pytest.raises(ConfigError):
            registry.create("codex", profile, SETTINGS)

    def test_available_name_list(self) -> None:
        registry = EngineRegistry()
        registry.register(ClaudeEngine)
        registry.register(CodexEngine)
        assert registry.available() == ["claude", "codex"]




class TestClaudeEngineBuildCommand:
    def test_new_session_uses_session_id_option(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        cmd = engine.build_command(request(resume=False))
        assert cmd[0] == "claude"
        assert "--session-id" in cmd
        assert "--resume" not in cmd
        idx = cmd.index("--session-id")
        assert cmd[idx + 1] == "11111111-1111-1111-1111-111111111111"

    def test_resumption_session_uses_resume_option(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        cmd = engine.build_command(request(resume=True))
        assert "--resume" in cmd
        assert "--session-id" not in cmd

    def test_attaches_add_dir_per_read_path(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        cmd = engine.build_command(request())
        add_dir_positions = [i for i, tok in enumerate(cmd) if tok == "--add-dir"]
        assert len(add_dir_positions) == 2
        assert cmd[add_dir_positions[0] + 1] == "/tmp/a"
        assert cmd[add_dir_positions[1] + 1] == "/tmp/b"

    def test_prompt_comes_last_after_the_double_dash(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        cmd = engine.build_command(request(prompt="-rf 로 시작하는 말"))
        assert cmd[-2:] == ["--", "-rf 로 시작하는 말"]

    def test_joins_the_allowed_tool_list_with_commas(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        cmd = engine.build_command(request(tools=ToolSelection.allow(["Read", "Grep", "Glob"])))
        idx = cmd.index("--allowedTools")
        assert cmd[idx + 1] == "Read,Grep,Glob"

    def test_it_passes_the_model_and_effort(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        cmd = engine.build_command(request(model="claude-opus-5", effort="high"))
        assert cmd[cmd.index("--model") + 1] == "claude-opus-5"
        assert cmd[cmd.index("--effort") + 1] == "high"

    def test_empty_effort_loads_default_value(self, tmp_path: Path) -> None:
        """An empty value would reach the CLI as --effort with no argument."""
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(request(effort=""))
        assert cmd[cmd.index("--effort") + 1] == DEFAULT_EFFORT

    def test_effort_not_in_ladder_becomes_default(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(request(effort="아무값"))
        assert cmd[cmd.index("--effort") + 1] == DEFAULT_EFFORT

    def test_claude_receives_whole_ladder(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        assert ClaudeEngine.supported_efforts == EFFORT_LEVELS
        cmd = engine.build_command(request(effort="max"))
        assert cmd[cmd.index("--effort") + 1] == "max"

    def test_excludes_user_settings(self, tmp_path: Path) -> None:
        """Otherwise the user ~/.claude/settings.json permissions.allow and hooks ride along on bot turns.

        project is excluded too: a channel workdir may be any repo whose .claude/settings.json
        injects env and hooks into the turn.
        """
        cmd = ClaudeEngine(claude_profile(tmp_path), SETTINGS).build_command(request())
        assert cmd[cmd.index("--setting-sources") + 1] == ""

    def test_guard_hook_is_loaded_even_without_default_file_or_progress_log(self, tmp_path: Path) -> None:
        """The guard dispatcher and the Stop review hook are engine defaults, so they ride on --settings
        every turn even with no settings file and no progress log.

        Permission deny does not belong here: guards are hooks, not permissions.
        """
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        cmd = engine.build_command(request())
        loaded_item = json.loads(cmd[cmd.index("--settings") + 1])
        pretool = loaded_item["hooks"]["PreToolUse"]
        assert [g["matcher"] for g in pretool] == ["*"]
        assert "guard/pretool/dispatch.py" in pretool[0]["hooks"][0]["command"]
        assert loaded_item["hooks"]["Stop"]
        assert not (loaded_item.get("permissions") or {}).get("deny")

    def test_turns_off_pr_and_commit_attribution_phrase(self, tmp_path: Path) -> None:
        """With --setting-sources "" the user attribution setting is gone, so PR bodies gained a
        Generated with Claude Code line. The engine default must overwrite even a profile that turns it on.
        """
        profile = claude_profile(tmp_path)
        path = profile.paths.engine_settings("claude")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"attribution": {"pr": "켜기"}}), encoding="utf-8")
        cmd = ClaudeEngine(profile, SETTINGS).build_command(request())
        loaded_item = json.loads(cmd[cmd.index("--settings") + 1])
        assert loaded_item["attribution"] == {"commit": "", "pr": ""}

    @staticmethod
    def writes_default_settings(profile, content: dict) -> None:
        path = profile.paths.engine_settings("claude")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(content), encoding="utf-8")

    def test_attaches_progress_log_even_if_missing_when_default_file_exists(self, tmp_path: Path) -> None:
        """With user settings excluded, deny has nowhere else to come from."""
        profile = claude_profile(tmp_path)
        self.writes_default_settings(profile, {"permissions": {"deny": ["Bash"]}})
        cmd = ClaudeEngine(profile, SETTINGS).build_command(request())
        loaded_item = json.loads(cmd[cmd.index("--settings") + 1])
        assert loaded_item["permissions"]["deny"] == ["Bash"]

    def test_default_file_and_progress_hook_go_as_one_value(self, tmp_path: Path) -> None:
        """--settings takes a single value; passing it twice makes the later one overwrite the earlier."""
        profile = claude_profile(tmp_path)
        self.writes_default_settings(profile, {"permissions": {"deny": ["Bash"]}})
        engine = ClaudeEngine(profile, SETTINGS)
        cmd = engine.build_command(request(progress_log=tmp_path / "p.log"))
        assert cmd.count("--settings") == 1
        loaded_item = json.loads(cmd[cmd.index("--settings") + 1])
        assert loaded_item["permissions"]["deny"] == ["Bash"]
        assert loaded_item["hooks"]["PreToolUse"]

    def test_default_file_hook_also_remains(self, tmp_path: Path) -> None:
        """If the progress hook overwrote the operator hook, that hook would silently stop running."""
        profile = claude_profile(tmp_path)
        self.writes_default_settings(
            profile,
            {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"command": "운영자"}]}]}},
        )
        engine = ClaudeEngine(profile, SETTINGS)
        cmd = engine.build_command(request(progress_log=tmp_path / "p.log"))
        loaded_item = json.loads(cmd[cmd.index("--settings") + 1])
        # operator hook + progress hook + guard dispatcher
        commands = [h["command"] for g in loaded_item["hooks"]["PreToolUse"] for h in g["hooks"]]
        assert len(commands) == 3
        assert commands[0] == "운영자"
        assert any("guard/pretool/dispatch.py" in c for c in commands)

    @staticmethod
    def uses_overlay(profile, level: str, content: dict) -> None:
        path = profile.paths.engine_settings(f"claude.{level}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(content), encoding="utf-8")

    def test_overlay_per_trust_level_is_loaded(self, tmp_path: Path) -> None:
        """Per-level overlays layer onto one common file; separate files per level would force
        keeping identical owner and trusted copies in sync.
        """
        from slack_cli_agent.auth.principal import TrustLevel

        profile = claude_profile(tmp_path)
        self.writes_default_settings(profile, {"permissions": {"deny": ["공통"]}})
        self.uses_overlay(profile, "general", {"permissions": {"deny": ["일반만"]}})
        engine = ClaudeEngine(profile, SETTINGS)

        general = engine.build_command(request(trust_level=TrustLevel.GENERAL))
        deny = json.loads(general[general.index("--settings") + 1])["permissions"]["deny"]
        assert deny == ["공통", "일반만"]

        owner = engine.build_command(request(trust_level=TrustLevel.OWNER))
        assert json.loads(owner[owner.index("--settings") + 1])["permissions"]["deny"] == ["공통"]

    def test_without_an_overlay_only_the_default_is_loaded(self, tmp_path: Path) -> None:
        """Per-level files are operational artifacts and may be absent."""
        from slack_cli_agent.auth.principal import TrustLevel

        profile = claude_profile(tmp_path)
        self.writes_default_settings(profile, {"permissions": {"deny": ["공통"]}})
        cmd = ClaudeEngine(profile, SETTINGS).build_command(
            request(trust_level=TrustLevel.GENERAL)
        )
        assert json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"] == ["공통"]

    def test_owner_request_receives_owner_overlay(self, tmp_path: Path) -> None:
        """_settings_value reads only request.trust_level; the controller bot never arrives as OWNER."""
        profile = claude_profile(tmp_path)
        self.writes_default_settings(profile, {"permissions": {"deny": ["공통"]}})
        self.uses_overlay(profile, "owner", {"permissions": {"deny": ["소유자전용"]}})
        engine = ClaudeEngine(profile, SETTINGS)

        cmd = engine.build_command(request(trust_level=TrustLevel.OWNER))
        assert json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"] == [
            "공통", "소유자전용",
        ]


class TestDelegationLedgerWriteBlocked:
    """The delegation ledger is JSON owned by the same OS user, so the by check only filters honest
    writers. A delegated turn writing a line there would make the next controller message count as
    delegated.
    """

    @staticmethod
    def _engine(tmp_path: Path) -> Any:
        primary = {"type": "claude", "binary": "claude", "model": "claude-sonnet-5"}
        data: dict[str, Any] = {
            "name": "example", "primary_engine": primary, "owner_user_id": "U1",
            "troubleshoot_channel": "C1", "state_dir": str(tmp_path / "state"),
            "delegation_ledger": str(tmp_path / "delegations.json"),
            "delegation_by": "mametchi",
            "delegation_record": str(tmp_path / "record.json"),
        }
        profile = Profile.from_dict(data)
        TestClaudeEngineBuildCommand.writes_default_settings(profile, {"permissions": {"deny": ["공통"]}})
        return ClaudeEngine(profile, SETTINGS)

    def test_non_owner_turn_gets_ledger_file_write_rejected(self, tmp_path: Path) -> None:
        engine = self._engine(tmp_path)
        cmd = engine.build_command(request(
            trust_level=TrustLevel.GENERAL, delegated=True,
            tools=ToolSelection.allow(["Read", "Bash", "Write", "Edit"]),
        ))
        deny = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"]
        ledger = (tmp_path / "delegations.json").resolve()
        assert f"Edit(/{ledger})" in deny
        assert f"Write(/{ledger})" in deny
        assert "공통" in deny

    def test_non_owner_turn_also_gets_delegation_record_write_used_by_this_bot_rejected(self, tmp_path: Path) -> None:
        """delegation_record is the ledger the paired bot reads; a non-owner turn writing there
        would forge a delegation to that bot.
        """
        engine = self._engine(tmp_path)
        cmd = engine.build_command(request(
            trust_level=TrustLevel.GENERAL, delegated=True,
            tools=ToolSelection.allow(["Read", "Bash", "Write", "Edit"]),
        ))
        deny = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"]
        record = (tmp_path / "record.json").resolve()
        assert f"Edit(/{record})" in deny
        assert f"Write(/{record})" in deny

    def test_owner_turn_is_not_blocked_by_ledger(self, tmp_path: Path) -> None:
        engine = self._engine(tmp_path)
        cmd = engine.build_command(request(trust_level=TrustLevel.OWNER))
        deny = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"]
        assert deny == ["공통"]


class TestOwnerFullAuthoritySettingsOverlay:
    """Really allowing Bash/Edit for a non-owner in an operator_full channel needs the --settings
    deny axis released too, not just the tool-name axis. Otherwise a tool is allowed by name while
    settings still denies it.
    """

    @staticmethod
    def _engine(tmp_path: Path, general_overlay: dict, operator_full_access_overlay: dict | None = None) -> Any:
        profile = claude_profile(tmp_path)
        TestClaudeEngineBuildCommand.writes_default_settings(profile, {})
        TestClaudeEngineBuildCommand.uses_overlay(profile, "general", general_overlay)
        if operator_full_access_overlay is not None:
            TestClaudeEngineBuildCommand.uses_overlay(profile, "operator_full", operator_full_access_overlay)
        return ClaudeEngine(profile, SETTINGS)

    def test_normal_general_request_receives_general_overlay_block_as_is(
        self, tmp_path: Path
    ) -> None:
        engine = self._engine(
            tmp_path, {"permissions": {"deny": ["Bash", "Edit", "Write", "NotebookEdit"]}}
        )
        cmd = engine.build_command(
            request(trust_level=TrustLevel.GENERAL, tools=ToolSelection.allow(["Read"]))
        )
        deny = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"]
        assert "Bash" in deny

    def test_general_request_with_bash_allowed_by_name_gets_operator_full_overlay_and_is_not_blocked(
        self, tmp_path: Path
    ) -> None:
        """Bash/Edit already in the allowlist means the policy layer granted operator_full,
        which is the only signal available here: the engine layer never sees the channel.
        """
        engine = self._engine(
            tmp_path,
            {"permissions": {"deny": ["Bash", "Edit", "Write", "NotebookEdit"]}},
            operator_full_access_overlay={"permissions": {"deny": []}},
        )
        cmd = engine.build_command(
            request(
                trust_level=TrustLevel.GENERAL,
                tools=ToolSelection.allow(["Read", "Bash", "Edit"]),
            )
        )
        deny = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"]
        assert "Bash" not in deny
        assert "Edit" not in deny

    def test_common_file_credential_block_remains_even_in_operator_full(
        self, tmp_path: Path
    ) -> None:
        profile = claude_profile(tmp_path)
        TestClaudeEngineBuildCommand.writes_default_settings(
            profile, {"permissions": {"deny": ["공통자격증명"]}}
        )
        TestClaudeEngineBuildCommand.uses_overlay(
            profile, "general", {"permissions": {"deny": ["Bash", "Edit"]}}
        )
        engine = ClaudeEngine(profile, SETTINGS)
        cmd = engine.build_command(
            request(trust_level=TrustLevel.GENERAL, tools=ToolSelection.allow(["Read", "Bash"]))
        )
        deny = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"]
        assert deny == ["공통자격증명"]

    def test_owner_request_not_changed_to_general_regardless_of_tool_name(
        self, tmp_path: Path
    ) -> None:
        """The allowlist signal is read only for GENERAL requests; an owner never takes this branch."""
        engine = self._engine(
            tmp_path, {"permissions": {"deny": ["Bash", "Edit", "Write", "NotebookEdit"]}}
        )
        cmd = engine.build_command(
            request(trust_level=TrustLevel.OWNER, tools=ToolSelection.allow(["Read", "Bash"]))
        )
        assert "--settings" not in cmd or json.loads(
            cmd[cmd.index("--settings") + 1]
        ).get("permissions", {}).get("deny", []) == []

    def test_trusted_request_receives_trusted_overlay_as_is_regardless_of_signal(
        self, tmp_path: Path
    ) -> None:
        """TRUSTED has no deny overlay to begin with, so it stays at its own level either way."""
        profile = claude_profile(tmp_path)
        TestClaudeEngineBuildCommand.writes_default_settings(profile, {})
        TestClaudeEngineBuildCommand.uses_overlay(
            profile, "trusted", {"permissions": {"deny": ["신뢰전용"]}}
        )
        TestClaudeEngineBuildCommand.uses_overlay(
            profile, "general", {"permissions": {"deny": ["Bash", "Edit"]}}
        )
        engine = ClaudeEngine(profile, SETTINGS)
        cmd = engine.build_command(
            request(trust_level=TrustLevel.TRUSTED, tools=ToolSelection.allow(["Read", "Bash"]))
        )
        deny = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"]
        assert deny == ["신뢰전용"]

    def test_broken_default_file_is_config_error(self, tmp_path: Path) -> None:
        from slack_cli_agent.core.errors import ConfigError

        profile = claude_profile(tmp_path)
        path = profile.paths.engine_settings("claude")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("json 이 아니다", encoding="utf-8")
        with pytest.raises(ConfigError):
            ClaudeEngine(profile, SETTINGS).build_command(request())

    def test_with_a_progress_log_the_tool_start_hook_is_registered(self, tmp_path: Path) -> None:
        import sys

        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        log_path = tmp_path / "progress" / "C1-1.0.log"
        cmd = engine.build_command(request(progress_log=log_path))
        loaded = json.loads(cmd[cmd.index("--settings") + 1])
        hooks = loaded["hooks"]["PreToolUse"][0]["hooks"]
        assert len(hooks) == 1
        # The engine env is a minimal allowlist, so python3 on PATH cannot be relied on.
        assert hooks[0]["command"].startswith(sys.executable)

    def test_path_containing_whitespace_is_passed_as_one_argument(self, tmp_path: Path) -> None:
        import shlex

        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        log_path = tmp_path / "빈 칸 있는 경로" / "C1-1.0.log"
        cmd = engine.build_command(request(progress_log=log_path))
        loaded = json.loads(cmd[cmd.index("--settings") + 1])
        command = loaded["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        assert shlex.split(command)[-1] == str(log_path)


class TestClaudeEngineNewSessionId:
    def test_returns_uuid_form(self, tmp_path: Path) -> None:
        import uuid

        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        sid = engine.new_session_id()
        assert uuid.UUID(sid)


class TestClaudeEngineParse:
    def test_a_normal_response_is_read_as_is(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        payload = {
            "result": "답변 본문",
            "session_id": "s1",
            "model": "claude-sonnet-5",
            "num_turns": 3,
            "usage": {"input_tokens": 1, "output_tokens": 2},
            "is_error": False,
        }
        resp = engine.parse(json.dumps(payload), "", 0)
        assert resp.ok is True
        assert resp.body == "답변 본문"
        assert resp.session_id == "s1"
        assert resp.turns == 3
        assert resp.usage == Usage(
            input_tokens=1, output_tokens=2,
            unavailable=frozenset({"cache_creation_tokens", "cache_read_tokens"}),
        )
        assert resp.failure_reason is None

    def test_empty_result_counts_as_failure(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        resp = engine.parse(json.dumps({"result": "  ", "is_error": False}), "", 0)
        assert resp.ok is False
        assert resp.failure_reason == "empty_response"

    def test_usage_dict_without_cache_key_is_undeterminable(self, tmp_path: Path) -> None:
        """claude must take the same from_native path as codex/gemini, or an identically shaped
        partial usage dict would be judged differently per engine.
        """
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        payload = {
            "result": "답", "session_id": "s1", "is_error": False,
            "usage": {"input_tokens": 1, "output_tokens": 2},
        }
        resp = engine.parse(json.dumps(payload), "", 0)
        assert resp.usage is not None
        assert resp.usage.unavailable == frozenset({"cache_creation_tokens", "cache_read_tokens"})

    def test_abnormal_exit_is_nonzero_exit(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        resp = engine.parse("이상한 출력", "에러", 1)
        assert resp.ok is False
        assert resp.failure_reason == "nonzero_exit"

    def test_rejection_splits_reason_by_model_refusal(self, tmp_path: Path) -> None:
        """A refusal exits 1 with only a generic failure body, which made a prompt refusal and a
        dead CLI look identical.
        """
        stdout = (
            "API Error: Opus 5's safeguards flagged this message "
            "(https://www.anthropic.com/legal/aup).\n\n"
            "Details: `[reasoning_extraction]`\n\nRequest ID: req_011Ch6Brx4HrL9FuVp8EGjRN"
        )
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        resp = engine.parse(stdout, "", 1)
        assert resp.ok is False
        assert resp.failure_reason == "model_refusal"
        assert resp.failure_detail.code == "reasoning_extraction"
        assert "reasoning_extraction" in resp.body

    def test_rejection_with_unreadable_category_is_also_model_refusal(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        resp = engine.parse("API Error: safeguards flagged this message", "", 1)
        assert resp.failure_reason == "model_refusal"
        assert resp.failure_detail.code == "unknown"

    def test_rejection_is_not_a_target_of_new_session_retry(self) -> None:
        from slack_cli_agent.session.manager import NO_RETRY_REASONS

        assert "model_refusal" in NO_RETRY_REASONS

    def test_non_json_is_bad_json(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        resp = engine.parse("{이건 json이 아니다", "", 0)
        assert resp.failure_reason == "bad_json"

    def test_429_status_code_is_limit_exhausted_even_on_abnormal_exit(self, tmp_path: Path) -> None:
        """subtype stays success while api_error_status is 429, so the exit code alone cannot catch it."""
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        payload = {"subtype": "success", "api_error_status": 429, "result": "limit · resets 3am"}
        resp = engine.parse(json.dumps(payload), "", 1)
        assert resp.ok is False
        assert resp.failure_reason == "usage_limit"

    def test_also_catches_limit_hint_phrases(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        payload = {"subtype": "success", "result": "You have hit your limit for this week"}
        resp = engine.parse(json.dumps(payload), "", 1)
        assert resp.failure_reason == "usage_limit"

    def test_is_error_subtype_containing_limit_means_limit_exhausted(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        payload = {"is_error": True, "subtype": "error_max_limit", "result": ""}
        resp = engine.parse(json.dumps(payload), "", 0)
        assert resp.failure_reason == "usage_limit"

    def test_is_error_limit_guidance_is_a_phrase_shown_to_humans(self, tmp_path: Path) -> None:
        """Limit detection and fallback happen on this path; with no notice a person sees only a
        failure mark and no reason.
        """
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        payload = {"is_error": True, "subtype": "error_max_limit", "result": ""}
        resp = engine.parse(json.dumps(payload), "", 0)
        assert resp.user_facing is True
        assert resp.body.strip()

    def test_general_is_error_does_not_post_guidance(self, tmp_path: Path) -> None:
        """A non-limit failure body adds nothing to the failure mark."""
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        payload = {"is_error": True, "subtype": "error_during_execution"}
        resp = engine.parse(json.dumps(payload), "", 0)
        assert resp.user_facing is False

    def test_general_is_error_is_not_a_limit(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        payload = {"is_error": True, "subtype": "error_during_execution"}
        resp = engine.parse(json.dumps(payload), "", 0)
        assert resp.ok is False
        assert resp.failure_reason == "is_error"

    def test_duration_ms_converted_to_seconds_into_elapsed(self, tmp_path: Path) -> None:
        """The claude result event reports duration_ms, and the engine fills elapsed from it,
        so elapsed_source is 'engine' rather than the runner wall clock.
        """
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        payload = {"result": "답", "is_error": False, "duration_ms": 4369}
        resp = engine.parse(json.dumps(payload), "", 0)
        assert resp.elapsed == pytest.approx(4.369)
        assert resp.elapsed_source == "engine"

    def test_without_duration_ms_elapsed_remains_undeterminable(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        payload = {"result": "답", "is_error": False}
        resp = engine.parse(json.dumps(payload), "", 0)
        assert resp.elapsed == 0.0
        assert resp.elapsed_source == "unknown"


class TestClaudeEngineDetectUsageLimit:
    def test_none_when_it_is_not_limit_exhaustion(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        resp = engine.parse(json.dumps({"result": "정상 답변"}), "", 0)
        assert engine.detect_usage_limit(resp) is None

    def test_returns_with_detail_when_it_is_limit_exhaustion(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        payload = {"subtype": "success", "api_error_status": 429, "result": "weekly limit · resets 3am"}
        resp = engine.parse(json.dumps(payload), "", 1)
        limit = engine.detect_usage_limit(resp)
        assert isinstance(limit, UsageLimit)
        assert "resets" in limit.detail




def codex_profile(tmp_path: Path, options: dict | None = None) -> Profile:
    fallback = {"type": "codex", "binary": "codex", "model": "gpt-5.6-sol",
               "options": options or {}}
    return profile_with(
        {"type": "claude", "binary": "claude", "model": "claude-sonnet-5"},
        fallback=fallback, tmp_path=tmp_path,
    )


class TestToolAxisDeclarationDerivedFromCommand:
    """If the declaration echoed the request value it would always match and audit nothing.

    Declare the axis only when the built command actually closed the tools.
    """

    def test_with_allowlist_closing_argument_is_carried_and_axis_is_declared_so(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        built_request = request(tools=ToolSelection.allow(["Read"]))
        assert "--tools" in engine.build_command(built_request)
        assert engine.capabilities_for(built_request).tool_restriction is ToolRestriction.EXACT_ALLOWLIST

    def test_when_the_closing_argument_is_missing_the_axis_drops_down(self, tmp_path: Path) -> None:
        class non_closing_claude(ClaudeEngine):
            def _tool_args(self, request: EngineRequest, mcp_servers: Mapping[str, Any]) -> list[str]:
                return ["--allowedTools", ",".join(request.tools.names)]

        engine = non_closing_claude(claude_profile(tmp_path), SETTINGS)
        built_request = request(tools=ToolSelection.allow(["Read"]))
        assert engine.capabilities_for(built_request).tool_restriction is ToolRestriction.NONE

    def test_a_blanket_prohibition_is_checked_in_the_same_place(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        built_request = request(tools=ToolSelection.forbid_all())
        assert engine.capabilities_for(built_request).tool_restriction is ToolRestriction.ALL_FORBIDDEN

    def test_without_a_limit_it_stays_none(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        built_request = request(tools=ToolSelection.unrestricted())
        assert engine.capabilities_for(built_request).tool_restriction is ToolRestriction.NONE


class TestCodexEngineBuildCommand:
    def test_new_thread_uses_developer_instructions_and_sandbox_workdir(self, tmp_path: Path) -> None:
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        cmd = engine.build_command(request(resume=False, model="gpt-5.6-sol"))
        assert cmd[0] == "codex"
        assert cmd[1] == "exec"
        assert "resume" not in cmd
        assert any(tok.startswith("developer_instructions=") for tok in cmd)
        assert any(tok.startswith("sandbox_mode=") for tok in cmd)
        assert "-C" in cmd
        # Constraint text is prepended to the prompt, so check the tail.
        assert cmd[-1].endswith("안녕")

    def test_read_only_allowlist_lowers_to_read_only_regardless_of_profile(self, tmp_path: Path) -> None:
        """codex has no tool argument, so an allowlist cannot be bound by name. When every allowed
        tool is a read tool, lowering the sandbox lets the OS block writes even if the model ignores
        the prompt.
        """
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(
            request(resume=False, model="gpt-5.6-sol", tools=ToolSelection.allow(["Read", "Grep"]))
        )
        assert 'sandbox_mode="read-only"' in cmd
        # read-only never gets automatic approval -- it doesn't need MCP writes.
        assert "--approve-for-me" not in cmd

    def test_read_only_allowlist_is_lowered_also_on_resumption_turn(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(request(
            resume=True, model="gpt-5.6-sol", session_id="t-1",
            tools=ToolSelection.allow(["Read"]),
        ))
        assert 'sandbox_mode="read-only"' in cmd

    def test_mixed_in_write_tools_use_the_profile_value_as_is(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(request(
            resume=False, model="gpt-5.6-sol", trust_level=TrustLevel.OWNER,
            tools=ToolSelection.allow(["Read", "Write"]),
        ))
        assert 'sandbox_mode="danger-full-access"' in cmd

    @pytest.mark.parametrize("trust_level", [TrustLevel.OWNER])
    def test_owner_and_controller_turn_of_a_workspace_write_profile_keep_writing(
        self, tmp_path: Path, trust_level: TrustLevel,
    ) -> None:
        """Fallback turns for the owner and configured controller must keep write tools.

        A read-only profile could otherwise override that authority after an automatic engine
        switch. A controller is OWNER; TRUSTED is a channel trusted_user, a non-owner, and runs
        read-only.
        """
        engine = CodexEngine(
            codex_profile(tmp_path, options={"sandbox": "workspace-write", "network": True}),
            SETTINGS,
        )
        cmd = engine.build_command(request(
            resume=False,
            trust_level=trust_level,
            tools=ToolSelection.allow(["Read", "Write", "Edit", "Bash"]),
        ))

        assert 'sandbox_mode="workspace-write"' in cmd
        assert "sandbox_workspace_write.network_access=true" in cmd
        assert "--approve-for-me" in cmd

    @pytest.mark.parametrize("skills", [["Skill(daily-quote)", "Skill(jira)"], ["Skill"]])
    def test_non_owner_read_turn_runs_read_only_even_with_skill_permission(
        self, tmp_path: Path, skills: list[str],
    ) -> None:
        """Skill(<name>) grants are not in the read-tool list, which turned a read turn into a
        write turn and opened workspace-write, network and auto approval with it.

        codex has no Skill tool, so the grant can neither block nor open anything there.
        """
        engine = CodexEngine(
            codex_profile(tmp_path, options={"sandbox": "workspace-write", "network": True}),
            SETTINGS,
        )
        tools = ToolSelection.allow(["Read", "Grep", "Glob", *skills])
        built_request = request(resume=False, trust_level=TrustLevel.GENERAL, tools=tools)
        cmd = engine.build_command(built_request)

        assert 'sandbox_mode="read-only"' in cmd
        assert "sandbox_workspace_write.network_access=true" not in cmd
        assert "--approve-for-me" not in cmd
        assert engine.blocks_outbound_writes(built_request)

    def test_non_owner_read_turn_closes_mcp_write_gate_even_with_skill_permission(
        self, tmp_path: Path,
    ) -> None:
        profile = profile_with(
            {"type": "claude", "binary": "claude", "model": "claude-sonnet-5"},
            fallback={"type": "codex", "binary": "codex", "model": "gpt-5.6-sol",
                      "options": {"sandbox": "workspace-write", "network": True}},
            tmp_path=tmp_path,
            mcp_servers={"jira": {"command": "jira-mcp",
                                  "turn_env": {"WRITE_ENABLED": "can_act"}}},
        )
        engine = CodexEngine(profile, SETTINGS)
        cmd = engine.build_command(request(
            resume=False, trust_level=TrustLevel.GENERAL,
            tools=ToolSelection.allow(["Read", "Grep", "Skill(jira)"]),
        ))

        assert not any("WRITE_ENABLED" in tok for tok in cmd)

    def test_a_tool_prohibited_turn_runs_as_read_only(self, tmp_path: Path) -> None:
        """A turn that uses no tool at all must not inherit the profile sandbox merely because the
        selection is not an allowlist.
        """
        profile = profile_with(
            {"type": "claude", "binary": "claude", "model": "claude-sonnet-5"},
            fallback={"type": "codex", "binary": "codex", "model": "gpt-5.6-sol",
                      "options": {"sandbox": "workspace-write", "network": True}},
            tmp_path=tmp_path,
            mcp_servers={"jira": {"command": "jira-mcp",
                                  "turn_env": {"WRITE_ENABLED": "can_act"}}},
        )
        engine = CodexEngine(profile, SETTINGS)
        built_request = request(resume=False, trust_level=TrustLevel.GENERAL,
                     tools=ToolSelection.forbid_all())
        cmd = engine.build_command(built_request)

        assert 'sandbox_mode="read-only"' in cmd
        assert "sandbox_workspace_write.network_access=true" not in cmd
        assert "--approve-for-me" not in cmd
        assert not any("WRITE_ENABLED" in tok for tok in cmd)
        assert engine.blocks_outbound_writes(built_request)

    def _delegated_codex(self, tmp_path: Path) -> CodexEngine:
        profile = profile_with(
            {"type": "claude", "binary": "claude", "model": "claude-sonnet-5"},
            fallback={"type": "codex", "binary": "codex", "model": "gpt-5.6-sol",
                      "options": {"sandbox": "workspace-write", "network": True}},
            tmp_path=tmp_path,
            mcp_servers={"jira": {"command": "jira-mcp",
                                  "turn_env": {"WRITE_ENABLED": "can_act"}}},
        )
        return CodexEngine(profile, SETTINGS)

    def test_delegation_turn_does_not_lower_sandbox_like_owner(self, tmp_path: Path) -> None:
        """A delegated turn starts from an owner turn, so the fallback engine keeps the owner
        sandbox and gets no read-only note.
        """
        engine = self._delegated_codex(tmp_path)
        for resume in (False, True):
            cmd = engine.build_command(request(
                resume=resume, trust_level=TrustLevel.GENERAL, delegated=True,
                tools=ToolSelection.allow(["Read", "Bash", "mcp__jira__create_issue"]),
            ))
            assert 'sandbox_mode="read-only"' not in cmd
            assert CodexEngine.DELEGATED_READONLY_NOTE not in cmd[-1]

    def test_non_delegated_non_owner_turn_has_no_delegation_guidance(self, tmp_path: Path) -> None:
        engine = self._delegated_codex(tmp_path)
        cmd = engine.build_command(request(
            resume=False, trust_level=TrustLevel.GENERAL,
            tools=ToolSelection.allow(["Read", "Bash"]),
        ))
        assert CodexEngine.DELEGATED_READONLY_NOTE not in cmd[-1]

    def test_not_lowered_when_mcp_tools_mixed_in(self, tmp_path: Path) -> None:
        """READ_ONLY_TOOLS holds built-in tools only, and the code cannot know whether an MCP tool
        writes outward, so the turn is not declared read-only.

        Checked as an owner turn: a non-owner turn is read-only regardless of tools unless the
        channel is operator_full.
        """
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(request(
            resume=False, model="gpt-5.6-sol", trust_level=TrustLevel.OWNER,
            tools=ToolSelection.allow(["Read", "mcp__github__search_code"]),
        ))
        assert 'sandbox_mode="danger-full-access"' in cmd

    def test_outside_writing_guidance_attached_even_to_turn_downgraded_by_request(self, tmp_path: Path) -> None:
        """The same note must go out when the request, not the profile, lowered the sandbox."""
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        built_request = request(resume=False, model="gpt-5.6-sol", tools=ToolSelection.allow(["Read"]))
        assert engine.blocks_outbound_writes(built_request)
        assert "curl" in engine.write_paths_note(built_request)

    def test_the_command_sandbox_matches_the_declared_isolation(self, tmp_path: Path) -> None:
        """A declaration that differs from the command makes the audit record point elsewhere."""
        from slack_cli_agent.engine.capability import ExecutionIsolation

        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        built_request = request(resume=False, model="gpt-5.6-sol", tools=ToolSelection.allow(["Read"]))
        assert engine.capabilities_for(built_request).execution_isolation is ExecutionIsolation.READONLY_SANDBOX
        assert 'sandbox_mode="read-only"' in engine.build_command(built_request)

    def test_resumption_thread_uses_resume_and_sandbox_mode(self, tmp_path: Path) -> None:
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        cmd = engine.build_command(request(resume=True, model="gpt-5.6-sol",
                                           session_id="thread-abc"))
        assert cmd[1] == "exec"
        assert cmd[2] == "resume"
        # The CLI keeps the first turn's instructions on a resumed session, so passing them again
        # has no effect.
        assert not any(tok.startswith("developer_instructions=") for tok in cmd)
        assert any("sandbox_mode=" in tok for tok in cmd)
        assert "thread-abc" in cmd

    def test_resumption_thread_loads_updated_guideline_in_prompt(self, tmp_path: Path) -> None:
        """System instructions change every turn (run_id, edited prompt files, per-request
        knowledge), so a resume turn reusing the old ones would behave unlike claude and gemini.
        """
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        cmd = engine.build_command(request(resume=True, model="gpt-5.6-sol",
                                           session_id="thread-abc",
                                           system_prompt="이번턴만의지침"))
        assert "이번턴만의지침" in cmd[-1]
        assert cmd[-1].endswith("안녕")
        # The mark only means anything between the instructions and the Slack input.
        guideline_end = cmd[-1].index("이번턴만의지침")
        marker = cmd[-1].index(UNTRUSTED_INPUT_MARK)
        assert guideline_end < marker < cmd[-1].index("안녕")

    def test_even_with_blank_guideline_a_marker_is_attached_to_the_slack_input(self, tmp_path: Path) -> None:
        """The review path resumes with system_prompt pinned empty; dropping the mark there would
        lose the untrusted-input marker on that path alone.
        """
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        cmd = engine.build_command(request(resume=True, model="gpt-5.6-sol",
                                           session_id="thread-abc",
                                           system_prompt=""))
        assert UNTRUSTED_INPUT_MARK in cmd[-1]
        assert cmd[-1].endswith("안녕")

    def test_requests_from_owner_and_control_bot_are_marked_as_instructions(self, tmp_path: Path) -> None:
        """A controller bot instruction was once refused because the mark said Slack input is data,
        so OWNER turns carry the directive mark instead.
        """
        from slack_cli_agent.auth.principal import TrustLevel
        from slack_cli_agent.engine.base import OWNER_INPUT_MARK
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        req = replace(request(resume=True, model="gpt-5.6-sol", session_id="thread-abc",
                              system_prompt="지침"), trust_level=TrustLevel.OWNER)
        cmd = engine.build_command(req)
        assert OWNER_INPUT_MARK in cmd[-1]
        assert UNTRUSTED_INPUT_MARK not in cmd[-1]

    def test_non_owner_request_keeps_material_marker(self, tmp_path: Path) -> None:
        from slack_cli_agent.auth.principal import TrustLevel
        from slack_cli_agent.engine.base import OWNER_INPUT_MARK
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        req = replace(request(resume=True, model="gpt-5.6-sol", session_id="thread-abc",
                              system_prompt="지침"), trust_level=TrustLevel.TRUSTED)
        cmd = engine.build_command(req)
        assert UNTRUSTED_INPUT_MARK in cmd[-1]
        assert OWNER_INPUT_MARK not in cmd[-1]

    def test_guideline_of_resumption_turn_is_same_layer_as_slack_input(self, tmp_path: Path) -> None:
        """Instructions carried inside one prompt string are not a native boundary; declaring NATIVE
        would make the contract check false.
        """
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        newcomer = engine.capabilities_for(request(resume=False, model="gpt-5.6-sol"))
        resumption = engine.capabilities_for(request(resume=True, model="gpt-5.6-sol",
                                              session_id="thread-abc"))
        assert newcomer.instruction_boundary is InstructionBoundary.NATIVE
        assert resumption.instruction_boundary is InstructionBoundary.PROMPT_ONLY

    def test_default_sandbox_does_not_restrict(self, tmp_path: Path) -> None:
        """A read-only default silently blocked writes whenever the profile omitted the option.

        Checked with an unrestricted request: a read-only allowlist lowers the sandbox regardless of
        the profile, so it would hide the profile default.
        """
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        cmd = engine.build_command(request(
            resume=False, model="gpt-5.6-sol", tools=ToolSelection.unrestricted(),
        ))
        assert 'sandbox_mode="danger-full-access"' in cmd

    def test_uses_sandbox_value_of_option(self, tmp_path: Path) -> None:
        profile = codex_profile(tmp_path, options={"sandbox": "workspace-write"})
        engine = CodexEngine(profile, SETTINGS)
        cmd = engine.build_command(request(
            resume=False, model="gpt-5.6-sol", tools=ToolSelection.unrestricted(),
        ))
        assert 'sandbox_mode="workspace-write"' in cmd
        # workspace-write is the one mode that needs MCP tools to actually
        # run under codex's headless approval_policy=never.
        assert "--approve-for-me" in cmd

    def test_reasoning_strength_explicit_even_when_effort_empty(self, tmp_path: Path) -> None:
        """Omitting it runs at the CLI default, which disagrees with the effort in the audit record."""
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(request(model="gpt-5.6-sol", effort=""))
        assert f'model_reasoning_effort="{DEFAULT_EFFORT}"' in cmd

    def test_effort_not_in_ladder_becomes_default(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(request(model="gpt-5.6-sol", effort="아무값"))
        assert f'model_reasoning_effort="{DEFAULT_EFFORT}"' in cmd


class TestCodexEngineDetectUsageLimit:
    def test_any_response_is_none(self, tmp_path: Path) -> None:
        """codex has no subscription limit, so reading one here would run fallback on a failure that
        is not a limit, even when the body quotes limit wording.
        """
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        normal = EngineResponse(
            ok=True, body="답", session_id="th-1", model_actual=None,
            elapsed=0.0, turns=None, usage=None,
        )
        limit_phrase = EngineResponse(
            ok=False, body="usage limit reached", session_id=None, model_actual=None,
            elapsed=0.0, turns=None, usage=None, failure_reason="nonzero_exit",
        )
        assert engine.detect_usage_limit(normal) is None
        assert engine.detect_usage_limit(limit_phrase) is None


class TestCodexEngineParse:
    def test_reads_body_and_thread_id_from_jsonl(self, tmp_path: Path) -> None:
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        lines = [
            json.dumps({"type": "thread.started", "thread_id": "th-1"}),
            json.dumps({"type": "item.completed",
                       "item": {"type": "agent_message", "text": "코덱스 답변"}}),
            json.dumps({"type": "turn.completed",
                       "usage": {"input_tokens": 5, "output_tokens": 6}}),
        ]
        resp = engine.parse("\n".join(lines), "", 0)
        assert resp.ok is True
        assert resp.body == "코덱스 답변"
        assert resp.session_id == "th-1"
        assert resp.usage == Usage(
            input_tokens=5, output_tokens=6,
            unavailable=frozenset({"cache_creation_tokens", "cache_read_tokens"}),
        )

    def test_empty_response_if_no_body(self, tmp_path: Path) -> None:
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        resp = engine.parse(json.dumps({"type": "thread.started", "thread_id": "th-2"}), "", 0)
        assert resp.ok is False
        assert resp.failure_reason == "empty_response"
        assert resp.session_id == "th-2"

    def test_abnormal_exit_is_nonzero_exit(self, tmp_path: Path) -> None:
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        resp = engine.parse("", "실패", 1)
        assert resp.failure_reason == "nonzero_exit"

    def test_non_jsonl_is_bad_json(self, tmp_path: Path) -> None:
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        resp = engine.parse("이건 jsonl이 아니다", "", 0)
        assert resp.failure_reason == "bad_json"

    def test_codex_specific_cache_key_moved_to_common_vocabulary(self, tmp_path: Path) -> None:
        """codex turn.completed reports cached_input_tokens and cache_write_input_tokens, not the
        claude cache key names, so looking up claude names only would always read zero.
        """
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        lines = [
            json.dumps({"type": "thread.started", "thread_id": "th-1"}),
            json.dumps({"type": "item.completed",
                       "item": {"type": "agent_message", "text": "답"}}),
            json.dumps({"type": "turn.completed", "usage": {
                "input_tokens": 58274, "cached_input_tokens": 34304,
                "cache_write_input_tokens": 100, "output_tokens": 232,
                "reasoning_output_tokens": 76,
            }}),
        ]
        resp = engine.parse("\n".join(lines), "", 0)
        assert resp.usage == Usage(
            input_tokens=58274, output_tokens=232, cache_creation_tokens=100, cache_read_tokens=34304,
        )
        assert resp.usage.unavailable == frozenset()

    def test_unjudgeable_if_no_cache_key_in_usage_dict(self, tmp_path: Path) -> None:
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        lines = [
            json.dumps({"type": "thread.started", "thread_id": "th-1"}),
            json.dumps({"type": "item.completed",
                       "item": {"type": "agent_message", "text": "답"}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 6}}),
        ]
        resp = engine.parse("\n".join(lines), "", 0)
        assert resp.usage is not None
        assert resp.usage.unavailable == frozenset({"cache_creation_tokens", "cache_read_tokens"})

    def test_codex_output_has_no_duration_so_elapsed_is_always_undeterminable(self, tmp_path: Path) -> None:
        """codex exec --json reports no elapsed field on any event, so the runner wall clock has to
        fill it in.
        """
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        lines = [
            json.dumps({"type": "thread.started", "thread_id": "th-1"}),
            json.dumps({"type": "item.completed",
                       "item": {"type": "agent_message", "text": "답"}}),
        ]
        resp = engine.parse("\n".join(lines), "", 0)
        assert resp.elapsed == 0.0
        assert resp.elapsed_source == "unknown"


class TestCodexEngineSandboxSignals:
    """A codex turn that exits successfully but was blocked by the sandbox, or escaped it through an
    outside tool, did not do the job. Those signals stay in raw so they are not buried in the
    success count.
    """

    def _parse(self, tmp_path: Path, items: list[dict]) -> EngineResponse:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        lines = [json.dumps({"type": "thread.started", "thread_id": "th-1"})]
        lines += [json.dumps({"type": "item.completed", "item": it}) for it in items]
        lines.append(json.dumps({"type": "item.completed",
                                 "item": {"type": "agent_message", "text": "답"}}))
        return engine.parse("\n".join(lines), "", 0)

    def test_collects_tool_call_names_into_raw(self, tmp_path: Path) -> None:
        resp = self._parse(tmp_path, [
            {"type": "mcp_tool_call", "server": "jira", "tool": "search", "status": "completed"},
        ])
        assert resp.ok is True
        assert resp.raw["tools"] == ["jira.search"]

    def test_shell_block_phrase_goes_into_blocked(self, tmp_path: Path) -> None:
        resp = self._parse(tmp_path, [
            {"type": "command_execution",
             "aggregated_output": "sed: /etc/x: Read-only file system"},
        ])
        assert resp.ok is True
        assert resp.raw["blocked"] == ["shell : Read-only file system"]

    def test_mcp_tool_block_phrase_goes_into_blocked(self, tmp_path: Path) -> None:
        resp = self._parse(tmp_path, [
            {"type": "mcp_tool_call", "server": "fs", "tool": "write", "status": "completed",
             "output": "patch rejected"},
        ])
        assert resp.raw["blocked"] == ["fs.write : patch rejected"]

    def test_a_word_on_the_command_line_is_not_a_false_positive_for_blocking(self, tmp_path: Path) -> None:
        # A blocked-message phrase inside the searched command string is not a real block.
        resp = self._parse(tmp_path, [
            {"type": "command_execution",
             "command": "grep 'Read-only file system' log.txt",
             "aggregated_output": "no matches"},
        ])
        assert resp.raw["blocked"] == []

    def test_successful_bypass_tool_goes_into_bypass(self, tmp_path: Path) -> None:
        resp = self._parse(tmp_path, [
            {"type": "mcp_tool_call", "server": "browser",
             "tool": "browser_run_code_unsafe", "status": "completed"},
        ])
        assert resp.raw["bypass"] == ["browser.browser_run_code_unsafe"]

    def test_failed_bypass_tool_is_not_bypass(self, tmp_path: Path) -> None:
        resp = self._parse(tmp_path, [
            {"type": "mcp_tool_call", "server": "browser",
             "tool": "browser_run_code_unsafe", "status": "failed",
             "error": {"message": "nope"}},
        ])
        assert resp.raw["bypass"] == []

    def test_a_clean_turn_has_empty_signals(self, tmp_path: Path) -> None:
        resp = self._parse(tmp_path, [
            {"type": "mcp_tool_call", "server": "jira", "tool": "search", "status": "completed"},
        ])
        assert resp.raw["blocked"] == []
        assert resp.raw["bypass"] == []


class TestPathGuidanceLoadedEvenWhenGuidelinesEmpty:
    """The review path calls with an empty system prompt. codex bundles both notes into one
    developer_instructions value, so an empty instruction dropped the notes with it and the turn no
    longer knew which paths it could read.
    """

    def test_even_with_blank_guideline_the_reading_path_is_stated(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(
            request(system_prompt="", readable_dirs=(tmp_path / "persona",))
        )
        assert any("읽을 수 있는 자리" in arg for arg in cmd)

    def test_even_with_blank_guideline_the_outside_writing_means_is_stated(self, tmp_path: Path) -> None:
        profile = profile_with(
            {"type": "codex", "binary": "codex", "model": "gpt-5",
             "options": {"sandbox": "read-only"}},
            tmp_path=tmp_path,
        )
        cmd = CodexEngine(profile, SETTINGS).build_command(request(system_prompt=""))
        assert any("curl" in arg for arg in cmd)

    def test_nothing_to_notify_attaches_nothing(self, tmp_path: Path) -> None:
        """Passing an empty value would make the CLI open the session with empty instructions."""
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(request(
            system_prompt="", readable_dirs=(), tools=ToolSelection.unrestricted(),
        ))
        assert not any("developer_instructions" in arg for arg in cmd)

    def test_gemini_also_notifies_under_the_same_condition(self, tmp_path: Path) -> None:
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(
            request(system_prompt="", readable_dirs=(tmp_path / "persona",))
        )
        assert any("읽을 수 있는 자리" in arg for arg in cmd)


class TestValuePublishedByCliPreservedEvenOnFailure:
    """codex session IDs are issued by the CLI. Dropping one on a failure response loses the rollout
    transcript, because that file is named after the thread ID.
    """

    def _failure_lines(self) -> str:
        return "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "th-1"}),
            json.dumps({"type": "turn.completed",
                        "usage": {"input_tokens": 5, "output_tokens": 6}}),
        ])

    def test_the_session_is_preserved_even_with_a_nonzero_exit_code(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        resp = engine.parse(self._failure_lines(), "터짐", 1)
        assert resp.ok is False
        assert resp.failure_reason == "nonzero_exit"
        assert resp.session_id == "th-1"

    def test_usage_is_preserved_even_with_a_nonzero_exit_code(self, tmp_path: Path) -> None:
        """A failed turn still spends tokens; skipping them makes totals smaller than reality."""
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        resp = engine.parse(self._failure_lines(), "터짐", 1)
        assert resp.usage is not None and resp.usage.input_tokens == 5

    def test_keeps_what_was_read_from_earlier_lines_even_if_a_later_line_is_broken(self, tmp_path: Path) -> None:
        """A CLI dying mid-run truncates the last line, which is when the transcript matters most."""
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        stdout = self._failure_lines() + '\n{"type": "item.compl'
        resp = engine.parse(stdout, "", 1)
        assert resp.session_id == "th-1"

    def test_leaves_empty_as_is_when_nothing_to_read(self, tmp_path: Path) -> None:
        """Do not invent a value that is not in the output."""
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        resp = engine.parse("", "터짐", 1)
        assert resp.session_id is None
        assert resp.usage is None

    def test_does_not_blow_up_when_format_inside_event_is_off(self, tmp_path: Path) -> None:
        """A non-object item raised AttributeError, which was not in the caught list, so not even a
        failure response came back.
        """
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        stdout = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "th-1"}),
            json.dumps({"type": "item.completed", "item": "문자열"}),
        ])
        resp = engine.parse(stdout, "", 0)
        assert resp.failure_reason == "bad_json"
        assert resp.session_id == "th-1"

    def test_not_written_when_session_id_is_not_a_string(self, tmp_path: Path) -> None:
        """Passing a number through would raise a type error downstream."""
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        resp = engine.parse(json.dumps({"type": "thread.started", "thread_id": 7}), "", 0)
        assert resp.session_id is None
        assert resp.failure_reason == "bad_json"

    def test_preserves_the_session_even_if_the_form_cannot_be_read(self, tmp_path: Path) -> None:
        """The bad_json verdict stays, but what was already read must not be thrown away."""
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        stdout = json.dumps({"type": "thread.started", "thread_id": "th-1"}) + "\n[1, 2]"
        resp = engine.parse(stdout, "", 0)
        assert resp.failure_reason == "bad_json"
        assert resp.session_id == "th-1"


class TestCodexEngineSessionIdFrom:
    def test_returns_thread_id_as_is(self, tmp_path: Path) -> None:
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        resp = engine.parse(
            "\n".join([
                json.dumps({"type": "thread.started", "thread_id": "th-9"}),
                json.dumps({"type": "item.completed",
                           "item": {"type": "agent_message", "text": "답"}}),
            ]),
            "", 0,
        )
        assert engine.session_id_from(resp) == "th-9"


class TestCodexEngineTurnBehavior:
    def test_readable_paths_note_makes_paths_into_a_sentence(self, tmp_path: Path) -> None:
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        note = engine.readable_paths_note((Path("/a"), Path("/b")))
        assert "/a" in note
        assert "/b" in note

    def test_missing_path_gives_empty_string(self, tmp_path: Path) -> None:
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        assert engine.readable_paths_note(()) == ""




class TestGeminiEngineBuildCommand:
    def engine(self, tmp_path: Path) -> GeminiEngine:
        return GeminiEngine(gemini_profile(tmp_path), SETTINGS)

    def test_attaches_add_dir_per_read_path(self, tmp_path: Path) -> None:
        cmd = self.engine(tmp_path).build_command(request(model="gemini-3.8-flash"))
        positions = [i for i, tok in enumerate(cmd) if tok == "--add-dir"]
        assert len(positions) == 2
        assert cmd[positions[0] + 1] == "/tmp/a"
        assert cmd[positions[1] + 1] == "/tmp/b"

    def test_no_add_dir_either_when_no_path_to_read(self, tmp_path: Path) -> None:
        cmd = self.engine(tmp_path).build_command(
            request(model="gemini-3.8-flash", readable_dirs=()),
        )
        assert "--add-dir" not in cmd

    def test_resumption_gives_session_id_to_conversation(self, tmp_path: Path) -> None:
        cmd = self.engine(tmp_path).build_command(request(model="gemini-3.8-flash", resume=True))
        assert cmd[cmd.index("--conversation") + 1] == "11111111-1111-1111-1111-111111111111"

    def test_new_session_has_no_conversation(self, tmp_path: Path) -> None:
        """agy issues conversation IDs itself and rejects a turn whose --conversation names an unknown ID."""
        cmd = self.engine(tmp_path).build_command(request(model="gemini-3.8-flash", resume=False))
        assert "--conversation" not in cmd

    def test_the_accepted_effort_is_only_low_medium_high(self, tmp_path: Path) -> None:
        """agy rejects xhigh as an invalid --effort."""
        assert GeminiEngine.supported_efforts == ("low", "medium", "high")

    def test_session_id_from_is_none_when_absent_from_the_response(self, tmp_path: Path) -> None:
        """This is where the placeholder becomes the real conversation ID; returning a value that is
        not there would make the next turn resume a conversation that does not exist.
        """
        engine = self.engine(tmp_path)
        absence = EngineResponse(
            ok=False, body="", session_id=None, model_actual=None,
            elapsed=0.0, turns=None, usage=None,
        )
        presence = dataclasses.replace(absence, session_id="conv-9")
        assert engine.session_id_from(absence) is None
        assert engine.session_id_from(presence) == "conv-9"


class TestGeminiExitCode:
    """agy --output-format json reports exit 1 together with status=ERROR on failure, and exit 0
    with SUCCESS otherwise. Permission denial also comes back as exit 0, so the exit code only adds
    a condition and never replaces the status check.
    """

    def test_a_nonzero_exit_code_is_a_failure_even_with_success(self, tmp_path: Path) -> None:
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        payload = {
            "conversation_id": "c1", "status": "SUCCESS", "response": "답",
            "duration_seconds": 2.0, "num_turns": 1, "usage": {},
        }
        resp = engine.parse(json.dumps(payload), "", 1)
        assert resp.ok is False
        assert resp.failure_reason == "nonzero_exit"
        assert resp.failure_detail.exit_code == 1

    def test_keeps_session_and_usage_even_when_judged_failure(self, tmp_path: Path) -> None:
        """Resume and usage totals read these values; dropping them makes the next turn a new
        conversation.
        """
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        payload = {
            "conversation_id": "c1", "status": "SUCCESS", "response": "답",
            "duration_seconds": 2.0, "num_turns": 3,
            "usage": {"input_tokens": 5, "output_tokens": 6},
        }
        resp = engine.parse(json.dumps(payload), "", 2)
        assert resp.session_id == "c1"
        assert resp.turns == 3
        assert resp.usage is not None and resp.usage.input_tokens == 5

    def test_status_error_keeps_that_reason(self, tmp_path: Path) -> None:
        """Overwriting the more specific reason with the exit code would erase the cause."""
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        payload = {"conversation_id": "", "status": "ERROR", "response": "", "error": "모델 없음"}
        resp = engine.parse(json.dumps(payload), "", 1)
        assert resp.failure_reason == "is_error"
        assert resp.body == "모델 없음"

    def test_with_exit_code_0_it_is_the_same_as_now(self, tmp_path: Path) -> None:
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        payload = {
            "conversation_id": "c1", "status": "SUCCESS", "response": "답",
            "duration_seconds": 2.0, "num_turns": 1, "usage": {},
        }
        assert engine.parse(json.dumps(payload), "", 0).ok is True


class TestGeminiEngineUsageAndElapsed:
    def test_agy_moves_cache_read_key_and_creation_key_is_undeterminable(self, tmp_path: Path) -> None:
        profile = gemini_profile(tmp_path)
        engine = GeminiEngine(profile, SETTINGS)
        payload = {
            "conversation_id": "c1", "status": "SUCCESS", "response": "답",
            "duration_seconds": 2.5, "num_turns": 1,
            "usage": {"input_tokens": 7, "output_tokens": 9, "thinking_tokens": 11,
                     "cache_read_tokens": 3, "total_tokens": 30},
        }
        resp = engine.parse(json.dumps(payload), "", 0)
        assert resp.usage == Usage(
            input_tokens=7, output_tokens=9, cache_read_tokens=3,
            unavailable=frozenset({"cache_creation_tokens"}),
        )

    def test_duration_seconds_used_as_elapsed_and_marked_engine_sourced(self, tmp_path: Path) -> None:
        """agy -p --output-format json already reports duration_seconds itself."""
        profile = gemini_profile(tmp_path)
        engine = GeminiEngine(profile, SETTINGS)
        payload = {
            "conversation_id": "c1", "status": "SUCCESS", "response": "답",
            "duration_seconds": 49.124253, "num_turns": 1, "usage": {},
        }
        resp = engine.parse(json.dumps(payload), "", 0)
        assert resp.elapsed == pytest.approx(49.124253)
        assert resp.elapsed_source == "engine"

    def test_missing_duration_seconds_key_itself_is_undeterminable(self, tmp_path: Path) -> None:
        profile = gemini_profile(tmp_path)
        engine = GeminiEngine(profile, SETTINGS)
        payload = {"conversation_id": "c1", "status": "SUCCESS", "response": "답", "usage": {}}
        resp = engine.parse(json.dumps(payload), "", 0)
        assert resp.elapsed == 0.0
        assert resp.elapsed_source == "unknown"




class TestEngineSwitcher:
    def test_not_a_transition_if_no_state_file(self, tmp_path: Path) -> None:
        switcher = EngineSwitcher(tmp_path / "engine_state.json")
        assert switcher.is_switched() is False
        assert switcher.is_approved() is False
        assert switcher.load() == {}

    def test_the_switch_is_recorded_immediately_and_approval_is_still_pending(self, tmp_path: Path) -> None:
        switcher = EngineSwitcher(tmp_path / "engine_state.json")
        switcher.begin_switch("weekly limit · resets 3am", engine_name="codex")
        assert switcher.is_switched() is True
        assert switcher.is_approved() is False

    def test_approving_makes_state_approved(self, tmp_path: Path) -> None:
        switcher = EngineSwitcher(tmp_path / "engine_state.json")
        switcher.begin_switch("detail", engine_name="codex")
        switcher.approve()
        assert switcher.is_approved() is True

    def test_rejection_means_not_approved_state(self, tmp_path: Path) -> None:
        switcher = EngineSwitcher(tmp_path / "engine_state.json")
        switcher.begin_switch("detail", engine_name="codex")
        switcher.deny()
        assert switcher.is_approved() is False
        assert switcher.load()["approval"] == "denied"

    def test_state_file_disappears_on_recovery(self, tmp_path: Path) -> None:
        path = tmp_path / "engine_state.json"
        switcher = EngineSwitcher(path)
        switcher.begin_switch("detail", engine_name="codex")
        assert path.exists()
        switcher.recover()
        assert not path.exists()
        assert switcher.is_switched() is False

    def test_before_the_interval_passes_it_does_not_probe_again(self, tmp_path: Path) -> None:
        switcher = EngineSwitcher(tmp_path / "engine_state.json", probe_interval_sec=600)
        switcher.begin_switch("detail", engine_name="codex")
        assert switcher.should_probe(switcher.load()["last_probe_at"] + 10) is False

    def test_after_the_interval_it_probes_again(self, tmp_path: Path) -> None:
        switcher = EngineSwitcher(tmp_path / "engine_state.json", probe_interval_sec=600)
        switcher.begin_switch("detail", engine_name="codex")
        started_at = switcher.load()["last_probe_at"]
        assert switcher.should_probe(started_at + 601) is True

    def test_recording_the_probe_clock_time_makes_the_next_verdict_start_from_then(self, tmp_path: Path) -> None:
        switcher = EngineSwitcher(tmp_path / "engine_state.json", probe_interval_sec=600)
        switcher.begin_switch("detail", engine_name="codex")
        switcher.mark_probed(1_000_000.0)
        assert switcher.load()["last_probe_at"] == 1_000_000.0
        assert switcher.should_probe(1_000_000.0 + 10) is False

    def test_limit_guidance_phrase_carries_the_reason(self, tmp_path: Path) -> None:
        switcher = EngineSwitcher(tmp_path / "engine_state.json")
        switcher.begin_switch("weekly limit · resets 3am", engine_name="codex")
        assert "weekly limit" in switcher.limit_reply()




class RecordingEngine(Engine):
    """Test double that never calls a real CLI and records build_command/parse calls."""

    name = "fake"

    def __init__(self, profile, settings, response: EngineResponse | None = None) -> None:
        super().__init__(profile, settings)
        self.built: list[EngineRequest] = []
        self.parsed: list[tuple[str, str, int]] = []
        self._response = response

    def build_command(self, request: EngineRequest) -> list[str]:
        self.built.append(request)
        return ["fake-bin", request.prompt]

    def parse(self, stdout: str, stderr: str, returncode: int) -> EngineResponse:
        self.parsed.append((stdout, stderr, returncode))
        if self._response is not None:
            return self._response
        return EngineResponse(
            ok=(returncode == 0), body=stdout, session_id=None, model_actual=None,
            elapsed=0.0, turns=None, usage=None,
        )

    def new_session_id(self) -> str:
        return "fake-session"

    def detect_usage_limit(self, response: EngineResponse) -> UsageLimit | None:
        if response.failure_reason == "usage_limit":
            return UsageLimit(detail=response.body, source="hint")
        return None


class pass_policy(EngineEnvironmentPolicy):
    """Returns the given environment unchanged, for tests that do not check isolation."""

    def __init__(self) -> None:
        super().__init__("test")

    def _base_env(self, source_env: Mapping[str, str]) -> dict[str, str]:
        return dict(source_env)


class TestEngineRunner:
    def test_executes_command_made_by_engine_and_parses_result(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = RecordingEngine(profile, SETTINGS)
        calls: list[Any] = []

        def fake_subprocess(cmd, cwd, timeout, env=None):
            calls.append((cmd, cwd, timeout))
            return FakeCompleted(stdout="답변", returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=pass_policy())
        resp = runner.run(engine, request())
        assert resp.ok is True
        assert resp.body == "답변"
        assert calls[0][0] == ["fake-bin", "안녕"]
        # The runner fills timeout_sec, and a call outside a turn has no turn key so it reads
        # "unknown".
        assert engine.built == [request(
            timeout_sec=SETTINGS.request_timeout_sec,
            engine_env={"TURN_ID": "unknown"}, turn_context={"turn_id": "unknown"},
        )]

    def test_puts_turn_closing_time_in_child_environment(self, tmp_path: Path) -> None:
        """The Stop hook and Bash guards read the remaining turn time, so the runner puts an
        absolute TURN_DEADLINE[_MONO] in the child environment.
        """
        import time as _time

        profile = claude_profile(tmp_path)
        engine = RecordingEngine(profile, SETTINGS)
        captured_env: list[Any] = []

        def fake_subprocess(cmd, cwd, timeout, env=None):
            captured_env.append(env)
            return FakeCompleted(stdout="답변", returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=pass_policy())
        before = _time.monotonic()
        runner.run(engine, request(), timeout_sec=900.0)
        after = _time.monotonic()

        env = captured_env[0]
        assert "TURN_DEADLINE" in env
        assert "TURN_DEADLINE_MONO" in env
        # The deadline is now plus the limit, so the remaining time must be about the limit.
        remaining = float(env["TURN_DEADLINE_MONO"]) - before
        assert 900.0 <= remaining <= 900.0 + (after - before) + 1.0

    def test_request_engine_env_reaches_child_via_claude_allowlist(self, tmp_path: Path) -> None:
        """The Stop hook advisor check needs POST_CHANNEL and ADVISOR_CHANNELS in the claude child
        environment, and names outside the allowlist are filtered out.
        """
        from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy

        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        captured_env: list[Any] = []

        def fake_subprocess(cmd, cwd, timeout, env=None):
            captured_env.append(env)
            return FakeCompleted(stdout="답변", returncode=0)

        runner = EngineRunner(
            SETTINGS, subprocess_runner=fake_subprocess,
            environment_policy=ClaudeEnvironmentPolicy("test"), source_env={"PATH": "/bin"},
        )
        runner.run(engine, request(engine_env={
            "POST_CHANNEL": "C_ADV",
            "ADVISOR_CHANNELS": "C_ADV,C_OTHER",
            "CODE_FIRST_CHANNELS": "C_CODE",
            "TURN_TIER": "owner_trusted",
            "NOT_ALLOWED": "x",
        }))

        env = captured_env[0]
        assert env["POST_CHANNEL"] == "C_ADV"
        assert env["ADVISOR_CHANNELS"] == "C_ADV,C_OTHER"
        assert env["CODE_FIRST_CHANNELS"] == "C_CODE"
        assert env["TURN_TIER"] == "owner_trusted"
        assert "NOT_ALLOWED" not in env

    def test_loaded_knowledge_goes_to_review_file_and_is_deleted_after_call(self, tmp_path: Path) -> None:
        """The Stop hook review could not see the knowledge file named in the system prompt, so the
        runner writes the body to a temp file and passes the path in the child environment.
        """
        from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy
        from slack_cli_agent.guard.finish_review import KNOWLEDGE_FILE_ENV

        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        body: list[str] = []
        path: list[str] = []

        def fake_subprocess(cmd, cwd, timeout, env=None):
            path.append(env[KNOWLEDGE_FILE_ENV])
            body.append(Path(env[KNOWLEDGE_FILE_ENV]).read_text(encoding="utf-8"))
            return FakeCompleted(stdout="답변", returncode=0)

        runner = EngineRunner(
            SETTINGS, subprocess_runner=fake_subprocess,
            environment_policy=ClaudeEnvironmentPolicy("test"), source_env={"PATH": "/bin"},
        )
        runner.run(engine, request(review_knowledge="status 4 = 배송완료"))

        assert body == ["status 4 = 배송완료"]
        assert not Path(path[0]).exists()

    def test_without_knowledge_the_inherited_inspection_path_is_not_carried_either(self, tmp_path: Path) -> None:
        from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy
        from slack_cli_agent.guard.finish_review import KNOWLEDGE_FILE_ENV

        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        captured_env: list[Any] = []

        def fake_subprocess(cmd, cwd, timeout, env=None):
            captured_env.append(env)
            return FakeCompleted(stdout="답변", returncode=0)

        runner = EngineRunner(
            SETTINGS, subprocess_runner=fake_subprocess,
            environment_policy=ClaudeEnvironmentPolicy("test"),
            source_env={"PATH": "/bin", KNOWLEDGE_FILE_ENV: "/tmp/other-call.md"},
        )
        runner.run(engine, request())

        assert KNOWLEDGE_FILE_ENV not in captured_env[0]

    def test_timeout_told_to_cli_equals_actual_restriction(self, tmp_path: Path) -> None:
        """agy takes its own limit through --print-timeout. If the runner kills it sooner, the CLI
        is still before its own limit and dies without cleaning up.
        """
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        captured_command: list[Any] = []

        def fake_subprocess(cmd, cwd, timeout, env=None):
            captured_command.append(cmd)
            return FakeCompleted(stdout=json.dumps(
                {"conversation_id": "c1", "status": "SUCCESS", "response": "답"}
            ), returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=pass_policy())
        runner.run(engine, request(), timeout_sec=120.0)
        assert f"{120 - int(GeminiEngine.PRINT_TIMEOUT_MARGIN_SEC)}s" in captured_command[0]

    def test_float_limit_is_also_cut_so_cli_ends_first(self, tmp_path: Path) -> None:
        """Rounding up would make the CLI finish after the runner, so the kill lands first."""
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        captured_command: list[Any] = []

        def fake_subprocess(cmd, cwd, timeout, env=None):
            captured_command.append(cmd)
            return FakeCompleted(stdout=json.dumps(
                {"conversation_id": "c1", "status": "SUCCESS", "response": "답"}
            ), returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=pass_policy())
        runner.run(engine, request(), timeout_sec=120.5)
        assert f"{120 - int(GeminiEngine.PRINT_TIMEOUT_MARGIN_SEC)}s" in captured_command[0]

    def test_filling_the_limit_leaves_the_source_request_unchanged(self, tmp_path: Path) -> None:
        """The caller reuses the same request, so mutating it would change the second run."""
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)

        def fake_subprocess(cmd, cwd, timeout, env=None):
            return FakeCompleted(stdout=json.dumps(
                {"conversation_id": "c1", "status": "SUCCESS", "response": "답"}
            ), returncode=0)

        built_request = request()
        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=pass_policy())
        runner.run(engine, built_request, timeout_sec=120.0)
        assert built_request.timeout_sec is None

    def test_without_a_limit_the_config_value_is_reported(self, tmp_path: Path) -> None:
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        captured_command: list[Any] = []

        def fake_subprocess(cmd, cwd, timeout, env=None):
            captured_command.append(cmd)
            return FakeCompleted(stdout=json.dumps(
                {"conversation_id": "c1", "status": "SUCCESS", "response": "답"}
            ), returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=pass_policy())
        runner.run(engine, request())
        anticipated = int(SETTINGS.request_timeout_sec - GeminiEngine.PRINT_TIMEOUT_MARGIN_SEC)
        assert f"{anticipated}s" in captured_command[0]

    def test_timeout_returns_timeout_failure(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = RecordingEngine(profile, SETTINGS)

        def fake_subprocess(cmd, cwd, timeout, env=None):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=pass_policy())
        resp = runner.run(engine, request())
        assert resp.ok is False
        assert resp.failure_reason == "timeout"
        assert resp.elapsed_source == "runner"

    def test_executor_fills_elapsed_with_wall_clock_if_engine_does_not(self, tmp_path: Path) -> None:
        """Only a response whose elapsed_source is 'unknown' gets the runner wall clock."""
        profile = claude_profile(tmp_path)
        engine = RecordingEngine(profile, SETTINGS)

        def fake_subprocess(cmd, cwd, timeout, env=None):
            time.sleep(0.05)
            return FakeCompleted(stdout="답변", returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=pass_policy())
        resp = runner.run(engine, request())
        assert resp.elapsed_source == "runner"
        assert resp.elapsed >= 0.05

    def test_executor_does_not_touch_elapsed_already_filled_by_engine(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine_response = EngineResponse(
            ok=True, body="답", session_id=None, model_actual=None,
            elapsed=9.9, turns=None, usage=None, elapsed_source=ElapsedSource.ENGINE,
        )
        engine = RecordingEngine(profile, SETTINGS, response=engine_response)

        def fake_subprocess(cmd, cwd, timeout, env=None):
            return FakeCompleted(stdout="{}", returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=pass_policy())
        resp = runner.run(engine, request())
        assert resp.elapsed == 9.9
        assert resp.elapsed_source == "engine"




class TestFallbackEngine:
    def _fallback(self, tmp_path: Path, primary_response=None, secondary_response=None):
        profile = codex_profile(tmp_path)
        primary = named(RecordingEngine, "claude")(profile, SETTINGS, response=primary_response)
        secondary = named(RecordingEngine, "codex")(profile, SETTINGS, response=secondary_response)
        switcher = EngineSwitcher(tmp_path / "engine_state.json")
        calls: list[Any] = []

        def fake_subprocess(cmd, cwd, timeout, env=None):
            calls.append(cmd)
            return FakeCompleted(stdout="", returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=pass_policy())
        return FallbackEngine(primary, secondary, switcher, runner), primary, secondary, switcher

    def test_configured_binary_belongs_to_the_engine_planned_for_this_turn(self, tmp_path: Path) -> None:
        fallback, primary, secondary, switcher = self._fallback(tmp_path)

        assert fallback.configured_binary() == primary.spec.binary
        switcher.begin_switch("weekly limit", engine_name="codex")
        switcher.approve()
        assert fallback.configured_binary() == secondary.spec.binary

    def test_request_running_on_secondary_after_switch_gets_secondary_form_session_id(self, tmp_path: Path) -> None:
        """The session ID format must belong to the CLI that actually receives the request."""
        fallback, primary, secondary, switcher = self._fallback(tmp_path)
        primary.new_session_id = lambda: "1차-형식"  # type: ignore[method-assign]
        secondary.new_session_id = lambda: "2차-형식"  # type: ignore[method-assign]
        switcher.begin_switch("weekly limit", engine_name="codex")
        switcher.approve()

        fallback.run(request(session_id=None))

        assert [r.session_id for r in secondary.built] == ["2차-형식"]

    def test_probe_tells_the_secondary_about_the_short_restriction(self, tmp_path: Path) -> None:
        """A probe runs on the short probe limit; telling the CLI the configured limit instead would
        cut it off before its own limit, with no cleanup.
        """
        fallback, _primary, secondary, switcher = self._fallback(tmp_path)
        switcher.begin_switch("weekly limit", engine_name="codex")

        fallback._probe_secondary(request())

        assert [r.timeout_sec for r in secondary.built] == [FallbackEngine.PROBE_TIMEOUT_SEC]

    def test_general_execution_after_approval_announces_config_restriction(self, tmp_path: Path) -> None:
        fallback, _primary, secondary, switcher = self._fallback(tmp_path)
        switcher.begin_switch("weekly limit", engine_name="codex")
        switcher.approve()

        fallback.run(request())

        assert [r.timeout_sec for r in secondary.built] == [SETTINGS.request_timeout_sec]

    def test_secondary_request_carries_budget_report_and_mcp_selection(self, tmp_path: Path) -> None:
        fallback, _primary, secondary, switcher = self._fallback(tmp_path)
        switcher.begin_switch("weekly limit", engine_name="codex")
        switcher.approve()

        fallback.run(request(
            budget_report={"bytes_after": 10}, mcp_selection=frozenset({"notion"}),
            session_id="1차-세션", resume=True, timeout_sec=1.0,
        ))

        built = secondary.built[0]
        assert built.budget_report == {"bytes_after": 10}
        assert built.mcp_selection == frozenset({"notion"})
        assert built.session_id != "1차-세션"
        assert built.resume is False
        assert built.timeout_sec == SETTINGS.request_timeout_sec

    def test_limit_notification_response_also_carries_the_requested_model(self, tmp_path: Path) -> None:
        """Before approval only a notice comes back, but that request is still recorded, so the
        model column must not be empty.
        """
        fallback, _primary, _secondary, switcher = self._fallback(tmp_path)
        switcher.begin_switch("weekly limit", engine_name="codex")

        resp = fallback.run(request(model="claude-opus-5"))

        assert resp.ok is False
        assert resp.model_asked == "claude-opus-5"

    def test_a_request_running_on_the_secondary_after_a_switch_gets_the_secondary_model(self, tmp_path: Path) -> None:
        """Passing the primary model name to the secondary CLI would name a model that does not exist."""
        fallback, _primary, secondary, switcher = self._fallback(tmp_path)
        switcher.begin_switch("weekly limit", engine_name="codex")
        switcher.approve()

        fallback.run(request(model="claude-sonnet-5"))

        assert [r.model for r in secondary.built] == ["gpt-5.6-sol"]

    def _owner_model_fallback(self, tmp_path: Path):
        profile = profile_with(
            {"type": "claude", "binary": "claude", "model": "claude-sonnet-5",
             "model_owner": "claude-opus-5"},
            fallback={"type": "codex", "binary": "codex", "model": "gpt-5.6-sol",
                      "model_owner": "gpt-5.6-pro"},
            tmp_path=tmp_path,
        )
        primary = named(RecordingEngine, "claude")(profile, SETTINGS)
        secondary = named(RecordingEngine, "codex")(profile, SETTINGS)
        switcher = EngineSwitcher(tmp_path / "engine_state.json")
        runner = EngineRunner(
            SETTINGS,
            subprocess_runner=lambda cmd, cwd, timeout, env=None: FakeCompleted(stdout="", returncode=0),
            environment_policy=pass_policy(),
        )
        switcher.begin_switch("weekly limit", engine_name="codex")
        switcher.approve()
        return FallbackEngine(primary, secondary, switcher, runner), secondary

    def test_owner_request_also_gets_secondary_default_model(self, tmp_path: Path) -> None:
        """The primary runs one model for every requester, so raising only the secondary to the
        owner model would split models by trust level again. Model names differ per engine, so the
        secondary default is used.
        """
        fallback, secondary = self._owner_model_fallback(tmp_path)
        fallback.run(request(model="claude-opus-5", trust_level=TrustLevel.OWNER))
        assert [r.model for r in secondary.built] == ["gpt-5.6-sol"]

    def test_general_request_receives_general_model_of_second_tier(self, tmp_path: Path) -> None:
        fallback, secondary = self._owner_model_fallback(tmp_path)
        fallback.run(request(model="claude-sonnet-5", trust_level=TrustLevel.GENERAL))
        assert [r.model for r in secondary.built] == ["gpt-5.6-sol"]

    def test_secondary_without_owner_model_uses_general_model(self, tmp_path: Path) -> None:
        fallback, _primary, secondary, switcher = self._fallback(tmp_path)
        switcher.begin_switch("weekly limit", engine_name="codex")
        switcher.approve()
        fallback.run(request(trust_level=TrustLevel.OWNER))
        assert [r.model for r in secondary.built] == ["gpt-5.6-sol"]

    def test_recovery_probe_running_as_first_attempt_receives_first_attempt_model(self, tmp_path: Path) -> None:
        """A request with no model must take the primary model even when the probe starts from the
        switched state.
        """
        ok = EngineResponse(ok=True, body="복구", session_id=None, model_actual=None,
                            elapsed=0, turns=None, usage=None)
        fallback, primary, secondary, switcher = self._fallback(tmp_path, primary_response=ok)
        switcher.begin_switch("weekly limit", engine_name="codex")
        switcher.approve()
        fallback._active = secondary
        switcher.mark_probed(0.0)

        fallback.run(request(model=None))

        assert [r.model for r in primary.built] == ["claude-sonnet-5"]

    def test_recovery_probe_as_first_attempt_receives_first_attempt_form_session_id(self, tmp_path: Path) -> None:
        """Routing is decided inside run(); taking the id earlier would hand a secondary-format id
        to the primary probe, which that CLI rejects.
        """
        ok = EngineResponse(ok=True, body="복구", session_id=None, model_actual=None,
                            elapsed=0, turns=None, usage=None)
        fallback, primary, secondary, switcher = self._fallback(tmp_path, primary_response=ok)
        primary.new_session_id = lambda: "1차-형식"  # type: ignore[method-assign]
        secondary.new_session_id = lambda: "2차-형식"  # type: ignore[method-assign]
        switcher.begin_switch("weekly limit", engine_name="codex")
        switcher.approve()
        fallback._active = secondary
        switcher.mark_probed(0.0)

        fallback.run(request(session_id=None))

        assert [r.session_id for r in primary.built] == ["1차-형식"]
        assert secondary.built == []

    def test_a_batch_request_does_not_consume_the_recovery_probe(self, tmp_path: Path) -> None:
        """A recovery probe spends one real request. If a background batch spends it and fails,
        last_probe_at moves and the next human request gets no recovery for a whole interval.
        """
        fallback, primary, secondary, switcher = self._fallback(tmp_path)
        switcher.begin_switch("weekly limit", engine_name="codex")
        switcher.approve()
        switcher.mark_probed(0.0)

        fallback.run(request(session_id=None), origin=CallOrigin.BACKGROUND)

        assert primary.built == []
        assert len(secondary.built) == 1
        assert switcher.should_probe(time.time()) is True

    def test_human_waiting_request_uses_recovery_probe(self, tmp_path: Path) -> None:
        ok = EngineResponse(ok=True, body="복구", session_id=None, model_actual=None,
                            elapsed=0, turns=None, usage=None)
        fallback, primary, _secondary, switcher = self._fallback(tmp_path, primary_response=ok)
        switcher.begin_switch("weekly limit", engine_name="codex")
        switcher.approve()
        switcher.mark_probed(0.0)

        response = fallback.run(request(session_id=None))

        assert response.body == "복구"
        assert len(primary.built) == 1
        assert switcher.is_switched() is False

    def test_normally_runs_on_the_primary_engine(self, tmp_path: Path) -> None:
        ok_response = EngineResponse(ok=True, body="1차 응답", session_id="s1",
                                     model_actual=None, elapsed=0, turns=None, usage=None)
        fallback, _primary, secondary, switcher = self._fallback(
            tmp_path, primary_response=ok_response)
        resp = fallback.run(request())
        assert resp.body == "1차 응답"
        assert switcher.is_switched() is False
        assert len(secondary.parsed) == 0

    def test_primary_limit_exhausted_auto_approves_and_answers_with_secondary_this_turn(self, tmp_path: Path) -> None:
        """A limit must not wait for approval: once the secondary answers the probe, approve and
        answer this very turn from the secondary.
        """
        limit_response = EngineResponse(
            ok=False, body="한도 소진", session_id=None, model_actual=None,
            elapsed=0, turns=None, usage=None, failure_reason="usage_limit",
            # A real claude limit response goes out to the person, so keeping it private here
            # would freeze a no-answer turn as correct.
            user_facing=True,
        )
        probe_response = EngineResponse(ok=True, body="OK", session_id=None,
                                        model_actual=None, elapsed=0, turns=None, usage=None)
        fallback, _primary, _secondary, switcher = self._fallback(
            tmp_path, primary_response=limit_response, secondary_response=probe_response)
        resp = fallback.run(request())
        assert resp.body == "OK"
        assert switcher.is_switched() is True
        assert switcher.is_approved() is True

    def test_secondary_confirmation_failure_does_not_approve_and_gives_limit_guidance(self, tmp_path: Path) -> None:
        limit_response = EngineResponse(
            ok=False, body="한도 소진", session_id=None, model_actual=None,
            elapsed=0, turns=None, usage=None, failure_reason="usage_limit",
            user_facing=True,
        )
        probe_fail = EngineResponse(ok=False, body="", session_id=None,
                                    model_actual=None, elapsed=0, turns=None, usage=None)
        fallback, _primary, _secondary, switcher = self._fallback(
            tmp_path, primary_response=limit_response, secondary_response=probe_fail)
        resp = fallback.run(request())
        assert resp.body == "한도 소진"
        assert switcher.is_switched() is True
        assert switcher.is_approved() is False

    def test_the_first_request_that_started_the_switch_also_answers_the_human(self, tmp_path: Path) -> None:
        """A primary failure response is private by default, so the request that caused the switch
        would end with no answer at all and the bot would look stuck.

        Checked with an unusable secondary, since a working secondary auto-approves and answers.
        """
        fallback, _primary, _secondary, _switcher = self._auth_failure_first(
            tmp_path, secondary_ok=False)

        resp = fallback.run(request())

        assert resp.user_facing is True
        assert "로그인" in resp.body
        assert resp.failure_reason == EngineSwitcher.AUTH_FAILURE

    def test_primary_answer_already_meant_for_human_is_used_as_is(self, tmp_path: Path) -> None:
        """The engine writes the limit notice itself; overwriting it would lose details like the
        reset time.
        """
        limit_response = EngineResponse(
            ok=False, body="주간 한도를 다 썼습니다. 목요일에 풀립니다.", session_id=None,
            model_actual=None, elapsed=0, turns=None, usage=None,
            failure_reason="usage_limit", user_facing=True,
        )
        probe = EngineResponse(ok=False, body="", session_id=None, model_actual=None,
                               elapsed=0, turns=None, usage=None)
        fallback, _primary, _secondary, _switcher = self._fallback(
            tmp_path, primary_response=limit_response, secondary_response=probe)

        resp = fallback.run(request())

        assert resp.body == "주간 한도를 다 썼습니다. 목요일에 풀립니다."

    def test_switched_but_not_yet_approved_only_limit_guidance_is_given(self, tmp_path: Path) -> None:
        fallback, primary, secondary, switcher = self._fallback(tmp_path)
        switcher.begin_switch("weekly limit", engine_name="codex")
        resp = fallback.run(request())
        assert resp.ok is False
        assert resp.failure_reason == "usage_limit"
        assert len(primary.parsed) == 0
        assert len(secondary.parsed) == 0

    def test_goes_to_secondary_engine_when_approved(self, tmp_path: Path) -> None:
        secondary_ok = EngineResponse(ok=True, body="코덱스 답변", session_id="th-1",
                                      model_actual=None, elapsed=0, turns=None, usage=None)
        fallback, _primary, secondary, switcher = self._fallback(
            tmp_path, secondary_response=secondary_ok)
        switcher.begin_switch("weekly limit", engine_name="codex")
        switcher.approve()
        resp = fallback.run(request())
        assert resp.body == "코덱스 답변"
        assert len(secondary.built) == 1
        # Sessions cannot be carried across engines, so a new one is opened.
        assert secondary.built[0].session_id == "fake-session"
        assert secondary.built[0].resume is False

    def test_when_the_interval_has_passed_and_the_primary_is_back_the_state_is_cleared(self, tmp_path: Path) -> None:
        recovered = EngineResponse(ok=True, body="다시 됩니다", session_id="s2",
                                   model_actual=None, elapsed=0, turns=None, usage=None)
        fallback, _primary, _secondary, switcher = self._fallback(
            tmp_path, primary_response=recovered)
        switcher.begin_switch("weekly limit", engine_name="codex")
        switcher.mark_probed(switcher.load()["switched_at"] - 700)
        resp = fallback.run(request())
        assert resp.body == "다시 됩니다"
        assert switcher.is_switched() is False


    def _auth_failure_first(self, tmp_path: Path, secondary_ok: bool = True):
        """Primary exits 1 and the failure is an expired login.

        With secondary_ok=False the secondary does not answer the probe either, so nothing is
        auto-approved.
        """
        failed = EngineResponse(
            ok=False, body="Codex 실행에 실패했습니다.", session_id=None, model_actual=None,
            elapsed=0, turns=None, usage=None, failure_reason="nonzero_exit",
        )
        probe = EngineResponse(ok=secondary_ok, body="OK" if secondary_ok else "",
                               session_id=None, model_actual=None,
                               elapsed=0, turns=None, usage=None)
        fallback, primary, secondary, switcher = self._fallback(
            tmp_path, primary_response=failed, secondary_response=probe)
        primary.detect_auth_failure = (  # type: ignore[method-assign]
            lambda response: "codex 로그인이 풀렸다."
        )
        return fallback, primary, secondary, switcher

    def test_switches_even_on_actual_codex_failure_output(self, tmp_path: Path) -> None:
        """When a double replaces detect_auth_failure, nothing checks that real stderr wording still
        leads to a switch, so this feeds the stderr codex actually prints.
        """
        codex = CodexEngine(codex_profile(tmp_path), SETTINGS)
        failure = codex.parse(
            stdout="",
            stderr="ERROR codex_login::auth::manager: Failed to refresh token: "
                   '401 Unauthorized: {"code": "refresh_token_invalidated"}',
            returncode=1,
        )
        probe_ok = EngineResponse(ok=True, body="OK", session_id=None, model_actual=None,
                                  elapsed=0, turns=None, usage=None)
        fallback, primary, _secondary, switcher = self._fallback(
            tmp_path, primary_response=failure, secondary_response=probe_ok)
        primary.detect_auth_failure = codex.detect_auth_failure  # type: ignore[method-assign]

        resp = fallback.run(request())

        assert switcher.reason() == EngineSwitcher.AUTH_FAILURE
        assert switcher.is_approved() is True
        assert resp.ok is True

    def test_when_login_lapses_the_second_tier_answers_from_that_request(self, tmp_path: Path) -> None:
        """An expired login left the switch waiting for approval even though the secondary answered
        the probe, so every request ended as a notice. Approve automatically, as with a limit.
        """
        fallback, _primary, secondary, switcher = self._auth_failure_first(tmp_path)

        resp = fallback.run(request())

        assert switcher.reason() == EngineSwitcher.AUTH_FAILURE
        assert switcher.is_approved() is True
        assert resp.ok is True and resp.body == "OK"
        assert len(secondary.built) == 2

    def test_primary_login_lapse_records_switch_state(self, tmp_path: Path) -> None:
        """A primary that cannot take any request for a while must trigger a switch even when it is
        not a limit; an expired login had no trigger and never moved to the secondary.
        """
        fallback, _primary, _secondary, switcher = self._auth_failure_first(tmp_path)

        fallback.run(request())

        assert switcher.is_switched() is True
        assert switcher.reason() == EngineSwitcher.AUTH_FAILURE

    def test_a_login_lapse_transition_gives_guidance_different_from_the_limit(self, tmp_path: Path) -> None:
        """A limit notice reads as something to wait out, so nobody would log in again.

        Checked on the unapproved path, where the secondary is unusable too.
        """
        fallback, _primary, _secondary, _switcher = self._auth_failure_first(
            tmp_path, secondary_ok=False)
        fallback.run(request())

        resp = fallback.run(request())

        assert resp.failure_reason == EngineSwitcher.AUTH_FAILURE
        assert "로그인" in resp.body
        assert "한도" not in resp.body

    def test_a_failure_other_than_login_expiry_is_not_a_transition_trigger(self, tmp_path: Path) -> None:
        """Treating every exit 1 as a trigger would switch engines after a single hiccup."""
        failed = EngineResponse(
            ok=False, body="Codex 실행에 실패했습니다.", session_id=None, model_actual=None,
            elapsed=0, turns=None, usage=None, failure_reason="nonzero_exit",
        )
        fallback, _primary, _secondary, switcher = self._fallback(
            tmp_path, primary_response=failed)

        fallback.run(request())

        assert switcher.is_switched() is False

    def test_for_login_expiry_the_recovery_check_period_is_longer_than_the_limit(self, tmp_path: Path) -> None:
        """Each probe is a real request, so one person waits out a primary failure per interval, and
        an expired login does not heal with time.
        """
        switcher = EngineSwitcher(tmp_path / "engine_state.json")
        switcher.begin_switch("로그인 만료", engine_name="codex",
                              reason=EngineSwitcher.AUTH_FAILURE)
        start = switcher.load()["switched_at"]

        assert switcher.should_probe(start + 700) is False
        assert switcher.should_probe(start + 3700) is True


class TestCodexLoginExpiryDetection:
    """The codex CLI exits 1 both for an expired login and for any other failure."""

    def _response(self, stderr: str) -> tuple[CodexEngine, EngineResponse]:
        engine = CodexEngine(codex_profile(Path("/tmp")), SETTINGS)
        return engine, engine.parse(stdout="", stderr=stderr, returncode=1)

    def test_token_revocation_phrase_present_is_seen_as_auth_failure(self) -> None:
        engine, resp = self._response(
            "ERROR codex_login::auth::manager: Failed to refresh token: 401 Unauthorized: "
            '{"code": "refresh_token_invalidated"}'
        )
        assert engine.detect_auth_failure(resp) is not None

    def test_401_alone_is_not_treated_as_auth_failure(self) -> None:
        """One MCP server returning 401 leaves the codex login itself intact."""
        engine, resp = self._response(
            "ERROR rmcp::transport::worker: worker quit with fatal: HTTP 401"
        )
        assert engine.detect_auth_failure(resp) is None

    def test_a_normal_response_is_not_an_authentication_failure(self) -> None:
        engine = CodexEngine(codex_profile(Path("/tmp")), SETTINGS)
        resp = EngineResponse(ok=True, body="답", session_id=None, model_actual=None,
                              elapsed=0, turns=None, usage=None)
        assert engine.detect_auth_failure(resp) is None


class TestEngineEnvironmentIsolation:
    """The runner must restrict the environment handed to an engine subprocess.

    Without that the child inherits the whole parent environment, carrying the Slack token and other
    engines' credentials along with the user's personal settings and sessions.
    """

    def test_a_given_policy_passes_its_result_to_the_subprocess(self, tmp_path: Path) -> None:
        seen: dict[str, Any] = {}

        def fake_run(cmd, cwd, timeout, env=None):
            seen["env"] = env
            return FakeCompleted(stdout="{}", returncode=0)

        class pinned_policy(EngineEnvironmentPolicy):
            def __init__(self) -> None:
                super().__init__("testbot")

            def _base_env(self, source_env: Mapping[str, str]) -> dict[str, str]:
                return {"PATH": "/usr/bin", "BOT_PROFILE": "testbot"}

        runner = EngineRunner(
            RuntimeSettings(), subprocess_runner=fake_run, environment_policy=pinned_policy(),
        )
        runner.run(RecordingEngine(claude_profile(tmp_path), SETTINGS), request())
        env = dict(seen["env"])
        env.pop("RIPGREP_CONFIG_PATH", None)
        assert env == {"PATH": "/usr/bin", "BOT_PROFILE": "testbot"}

    def test_failing_to_build_the_policy_stops_before_the_preparation_step(self, tmp_path: Path) -> None:
        """prepare() writes settings files, so checking the policy afterwards would leave files for
        a request that never runs. The failure comes back as a response: a raw raise would leave no
        user-facing notice and no audit record.
        """
        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)  # the profile has no fake block
        runner = EngineRunner(RuntimeSettings(), subprocess_runner=lambda *a, **k: None)
        resp = runner.run(engine, request())
        assert resp.failure_reason == "engine_config"
        assert engine.built == []

    def test_without_a_policy_the_engines_own_policy_is_used(self, tmp_path: Path) -> None:
        """A fallback runs as a different engine with a different home; one policy pinned on the
        runner would make the secondary run under the primary's home.
        """
        seen: dict[str, Any] = {}

        def fake_run(cmd, cwd, timeout, env=None):
            seen["env"] = env
            return FakeCompleted(stdout="{}", returncode=0)

        profile = profile_with(
            {"type": "claude", "binary": "claude", "model": "m"}, tmp_path=tmp_path,
            fallback={"type": "codex", "binary": "codex", "model": "m2",
                      "home_dir": str(tmp_path / "codex-home")},
        )
        runner = EngineRunner(RuntimeSettings(), subprocess_runner=fake_run)

        runner.run(ClaudeEngine(profile, SETTINGS), request())
        assert "CODEX_HOME" not in seen["env"]

        runner.run(CodexEngine(profile, SETTINGS), request())
        assert seen["env"]["CODEX_HOME"] == str(tmp_path / "codex-home")


class TestEngineCallComponents:
    """Wrappers around one engine invocation.

    The pipeline must not know whether a fallback is configured. Calling `EngineRunner.run()`
    directly skips `FallbackEngine.run()`, so a limit never switches engines or records state.
    """

    def test_direct_execution_goes_through_the_executor(self, tmp_path: Path) -> None:
        from slack_cli_agent.engine.runner import DirectInvoker

        invoked_item: list[tuple[Any, Any]] = []
        response = EngineResponse(ok=True, body="답", session_id=None, model_actual=None,
                             elapsed=0, turns=None, usage=None)

        class executor_stub:
            def run(self, engine: Engine, request: EngineRequest,
                    timeout_sec: float | None = None) -> EngineResponse:
                invoked_item.append((engine, request))
                return response

        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        built_request = request()
        # The double does not subclass EngineRunner: this checks delegation through run alone.
        invoker = DirectInvoker(executor_stub(), engine)  # type: ignore[arg-type]
        assert invoker.invoke(built_request) is response
        assert invoked_item == [(engine, built_request)]

    def _auth_failure_run(self, tmp_path: Path, stderr: str, notify: Any, clock: Any = None) -> Any:
        from slack_cli_agent.engine.runner import DirectInvoker

        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        failure = engine.parse(stdout="", stderr=stderr, returncode=1)

        class executor_stub:
            def run(self, engine: Engine, request: EngineRequest,
                    timeout_sec: float | None = None) -> EngineResponse:
                return failure

        kwargs: dict[str, Any] = {"notify": notify}
        if clock is not None:
            kwargs["clock"] = clock
        return DirectInvoker(executor_stub(), engine, **kwargs)  # type: ignore[arg-type]

    def test_direct_execution_also_shows_a_login_expiry_to_the_human(self, tmp_path: Path) -> None:
        """With no fallback a codex exit 1 stayed private and the thread went silent."""
        notification: list[str] = []
        invoker = self._auth_failure_run(
            tmp_path,
            "ERROR: Your access token could not be refreshed because your refresh token "
            "was already used. Please log out and sign in again.",
            notification.append,
        )
        response = invoker.invoke(request())
        assert response.ok is False
        assert response.user_facing is True
        assert response.failure_reason == "auth_failure"
        assert "로그인" in response.body
        assert len(notification) == 1

    def test_the_login_lapse_notification_goes_out_once_within_the_interval(self, tmp_path: Path) -> None:
        notification: list[str] = []
        clock_time = [1000.0]
        invoker = self._auth_failure_run(
            tmp_path, "Please log out and sign in again", notification.append, clock=lambda: clock_time[0]
        )
        invoker.invoke(request())
        clock_time[0] += 60
        invoker.invoke(request())
        assert len(notification) == 1
        clock_time[0] += 3600
        invoker.invoke(request())
        assert len(notification) == 2

    def test_direct_execution_does_not_touch_other_failures(self, tmp_path: Path) -> None:
        notification: list[str] = []
        invoker = self._auth_failure_run(tmp_path, "some other crash", notification.append)
        response = invoker.invoke(request())
        assert response.failure_reason == "nonzero_exit"
        assert response.user_facing is False
        assert notification == []

    def test_fallback_execution_calls_the_engines_own_run(self) -> None:
        """Going through the runner would skip the switch decision."""
        from slack_cli_agent.engine.runner import FallbackInvoker

        invoked_item: list[Any] = []
        response = EngineResponse(ok=True, body="전환된 답", session_id=None, model_actual=None,
                             elapsed=0, turns=None, usage=None)

        class fallback_stub:
            def run(self, request: EngineRequest,
                    origin: CallOrigin = CallOrigin.INTERACTIVE) -> EngineResponse:
                invoked_item.append(request)
                return response

        built_request = request()
        # The double does not subclass FallbackEngine: this checks delegation through run alone.
        invoker = FallbackInvoker(fallback_stub())  # type: ignore[arg-type]
        assert invoker.invoke(built_request) is response
        assert invoked_item == [built_request]


class TestUsageSerialization:
    """An audit record is one JSON line, so a Usage field of a non-JSON type loses the whole record
    for that request and fails the request itself.
    """

    def test_dict_for_audit_serializes_directly_to_json(self) -> None:
        usage = Usage.from_native({"input_tokens": 3}, {"input_tokens": "input_tokens"})
        assert json.loads(json.dumps(usage.as_audit_dict()))["input_tokens"] == 3

    def test_undeterminable_fields_remain_as_list(self) -> None:
        usage = Usage.from_native({"input_tokens": 3}, {"input_tokens": "input_tokens"})
        record = usage.as_audit_dict()
        assert sorted(record["unavailable"]) == ["cache_creation_tokens", "cache_read_tokens", "output_tokens"]

    def test_no_undeterminable_gives_empty_list(self) -> None:
        usage = Usage.from_native(
            dict.fromkeys(("input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens"), 1),
            {n: n for n in ("input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens")},
        )
        assert usage.as_audit_dict()["unavailable"] == []


class TestSessionIdCreatedAtExecutionTime:
    """A session ID format belongs to the CLI that receives it, and which engine runs a request is
    decided only at call time (fallback switch, recovery probe), so the ID is issued there too.
    A caller minting it in advance would hide a format mismatch.
    """

    def _runner(self) -> EngineRunner:
        def fake_subprocess(cmd, cwd, timeout, env=None):
            return FakeCompleted(stdout="", returncode=0)

        return EngineRunner(SETTINGS, subprocess_runner=fake_subprocess,
                            environment_policy=pass_policy())

    def test_blank_send_fills_in_value_the_engine_made(self, tmp_path: Path) -> None:
        engine = RecordingEngine(codex_profile(tmp_path), SETTINGS)
        self._runner().run(engine, request(session_id=None))
        assert [r.session_id for r in engine.built] == ["fake-session"]

    def test_does_not_overwrite_existing_value(self, tmp_path: Path) -> None:
        """resume continues an existing session, so replacing the id would break the conversation."""
        engine = RecordingEngine(codex_profile(tmp_path), SETTINGS)
        self._runner().run(engine, request(session_id="기존-세션", resume=True))
        assert [r.session_id for r in engine.built] == ["기존-세션"]

    @pytest.mark.parametrize("blank_value", [None, ""])
    def test_not_yet_decided_blocks_command_assembly(self, blank_value: str | None) -> None:
        """Calling an engine without EngineRunner skips the place that knows the format.

        An empty string counts too: it reaches the CLI as an empty argument and is harder to trace.
        """
        with pytest.raises(ValueError):
            request(session_id=blank_value).require_session_id()


class TestModelAlsoDecidedByExecutionEngine:
    """Model name formats differ per engine, and which engine runs a request is decided only at call
    time, so model=None is resolved there as well.

    These tests read the assembled command line, not the EngineRequest: the request object alone
    does not show whether the filled value is valid for that engine's CLI.
    """

    def _capture(self, engine: Engine, req: EngineRequest) -> list[str]:
        record: list[list[str]] = []

        def fake_subprocess(cmd, cwd, timeout, env=None):
            record.append(list(cmd))
            return FakeCompleted(stdout="", returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess,
                              environment_policy=pass_policy())
        runner.run(engine, req)
        return record[0]

    def _model_arg(self, cmd: list[str], flag: str) -> str:
        return cmd[cmd.index(flag) + 1]

    def test_claude_gets_its_own_profile_model(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        cmd = self._capture(engine, request(model=None, workdir=tmp_path))
        assert self._model_arg(cmd, "--model") == "claude-sonnet-5"

    def test_codex_gets_its_own_profile_model(self, tmp_path: Path) -> None:
        profile = profile_with(
            {"type": "codex", "binary": "codex", "model": "gpt-5.6-sol"}, tmp_path=tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        cmd = self._capture(engine, request(model=None, workdir=tmp_path))
        assert self._model_arg(cmd, "-m") == "gpt-5.6-sol"

    def test_gemini_receives_its_own_profile_model(self, tmp_path: Path) -> None:
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        cmd = self._capture(engine, request(model=None, workdir=tmp_path))
        assert self._model_arg(cmd, "--model") == "gemini-3.8-flash"

    def test_model_chosen_by_the_call_site_goes_through_as_is(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        cmd = self._capture(engine, request(model="claude-opus-5", workdir=tmp_path))
        assert self._model_arg(cmd, "--model") == "claude-opus-5"

    @pytest.mark.parametrize("blank_value", [None, ""])
    def test_not_yet_decided_blocks_command_assembly(self, blank_value: str | None) -> None:
        with pytest.raises(ValueError):
            request(model=blank_value).require_model()


class TestFailureReasonDiagnosticValue:
    """A failure log carrying only the reason and a body length hides the real cause, which sits in
    raw where nobody reads it, so engine-produced values are promoted into the log.

    A value is a number or a word from a fixed list. Character filtering would let an ASCII secret
    through, so this has to be an allowlist rather than a denylist.
    """

    def test_only_included_items_appear_with_their_names(self) -> None:
        assert str(FailureDetail(exit_code=1, code="error_max_turns")) == "exit_code=1 code=error_max_turns"

    def test_item_not_put_in_is_missing(self) -> None:
        assert str(FailureDetail(exit_code=2)) == "exit_code=2"

    def test_exit_code_0_is_also_included(self) -> None:
        """0 is not a missing value: failing after a clean exit is itself the diagnosis."""
        assert str(FailureDetail(exit_code=0)) == "exit_code=0"

    def test_empty_diagnostic_value_is_false(self) -> None:
        assert not FailureDetail()
        assert FailureDetail(exit_code=0)

    def test_empty_diagnostic_value_becomes_empty_string(self) -> None:
        assert str(FailureDetail()) == ""

    def test_an_unknown_word_keeps_only_its_length(self) -> None:
        """Conversation text put in an enum slot by the CLI must not leak out."""
        assert str(FailureDetail(code="내부 대화 내용 유출")) == "code=unknown:11"

    def test_ascii_secret_keeps_only_length(self) -> None:
        assert str(FailureDetail(code="xoxb-1234567890-abcdef")) == "code=unknown:22"

    def test_path_also_keeps_only_length(self) -> None:
        assert str(FailureDetail(code="/Users/example/비밀/파일.md")) == "code=unknown:23"

    def test_known_word_is_left_as_is(self) -> None:
        assert str(FailureDetail(code="SUCCESS")) == "code=SUCCESS"

    def test_claude_abnormal_exit_carries_exit_code(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        assert str(engine.parse("이상한 출력", "에러", 3).failure_detail) == "exit_code=3"

    def test_claude_is_error_carries_subtype(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = {"type": "result", "is_error": True, "subtype": "error_max_turns"}
        assert str(engine.parse(json.dumps(payload), "", 0).failure_detail) == "code=error_max_turns"

    def test_claude_blank_response_also_leaves_diagnostic_values(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = {"type": "result", "result": "   ", "session_id": "s1"}
        emitted_item = engine.parse(json.dumps(payload), "", 0)
        assert emitted_item.failure_reason == "empty_response"
        assert emitted_item.failure_detail

    def test_codex_abnormal_exit_carries_exit_code(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        assert str(engine.parse("", "실패", 7).failure_detail) == "exit_code=7"

    def test_a_gemini_failure_state_carries_status(self, tmp_path: Path) -> None:
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        payload = {"status": "ERROR", "error": "사용자 대화가 섞일 수 있는 문구"}
        assert str(engine.parse(json.dumps(payload), "", 0).failure_detail) == "code=ERROR"

    def test_a_gemini_blank_response_also_leaves_diagnostic_values(self, tmp_path: Path) -> None:
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        payload = {"status": "SUCCESS", "response": "  "}
        emitted_item = engine.parse(json.dumps(payload), "", 0)
        assert emitted_item.failure_reason == "empty_response"
        assert emitted_item.failure_detail

    def test_cannot_put_string_in_numeric_slot(self) -> None:
        """Type annotations stop nothing at runtime; without this check FailureDetail is advice,
        not a boundary.
        """
        with pytest.raises(TypeError):
            FailureDetail(exit_code="대화 내용")  # type: ignore[arg-type]

    def test_cannot_put_boolean_in_numeric_slot(self) -> None:
        with pytest.raises(TypeError):
            FailureDetail(stdout_chars=True)  # type: ignore[arg-type]

    def test_a_non_string_cannot_be_put_in_the_word_slot(self) -> None:
        with pytest.raises(TypeError):
            FailureDetail(code=123)  # type: ignore[arg-type]

    def test_cannot_put_string_in_diagnostic_value_slot_of_response(self) -> None:
        with pytest.raises(TypeError):
            EngineResponse(
                ok=False, body="", session_id=None, model_actual=None, elapsed=0.0,
                turns=None, usage=None, failure_detail="xoxb-비밀",  # type: ignore[arg-type]
            )

    def test_successful_response_has_no_diagnostic_value(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = {"type": "result", "result": "답", "session_id": "s1"}
        assert not engine.parse(json.dumps(payload), "", 0).failure_detail




class TestReadsToolNamesFromEngineStdout:
    """codex carries the tool name in item.type of item.started/item.completed, agy in
    step_update.tool_name.
    """

    def codex(self, tmp_path: Path) -> CodexEngine:
        return CodexEngine(profile_with({"type": "codex", "binary": "codex", "model": "gpt-5"},
                                        tmp_path=tmp_path), SETTINGS)

    def gemini(self, tmp_path: Path) -> GeminiEngine:
        return GeminiEngine(gemini_profile(tmp_path), SETTINGS)

    def test_codex_emits_item_type_of_item_started(self, tmp_path: Path) -> None:
        line = json.dumps({"type": "item.started",
                           "item": {"id": "item_1", "type": "command_execution", "command": "ls"}})
        assert self.codex(tmp_path).progress_tool_name(line) == "command_execution"

    def test_codex_also_reads_item_completed(self, tmp_path: Path) -> None:
        line = json.dumps({"type": "item.completed", "item": {"type": "file_change"}})
        assert self.codex(tmp_path).progress_tool_name(line) == "file_change"

    def test_codex_emits_blank_value_for_non_tool_event(self, tmp_path: Path) -> None:
        engine = self.codex(tmp_path)
        assert engine.progress_tool_name(json.dumps({"type": "turn.started"})) == ""
        assert engine.progress_tool_name(json.dumps({"type": "thread.started", "thread_id": "x"})) == ""

    def test_gemini_emits_tool_name_for_a_tool_step(self, tmp_path: Path) -> None:
        line = json.dumps({"event": "step_update",
                           "step_update": {"step_type": "tool", "tool_name": "run_command"}})
        assert self.gemini(tmp_path).progress_tool_name(line) == "run_command"

    def test_gemini_emits_blank_value_for_an_unknown_step(self, tmp_path: Path) -> None:
        """Other step types do not say what is going on, so no name is reported for them."""
        engine = self.gemini(tmp_path)
        line = json.dumps({"event": "step_update", "step_update": {"step_type": "plan"}})
        assert engine.progress_tool_name(line) == ""
        assert engine.progress_tool_name(json.dumps({"event": "init", "init": {"tools": ["a"]}})) == ""

    @pytest.mark.parametrize("line", ["", "   ", "{깨진", "[]", "null"])
    def test_a_line_with_a_broken_form_is_a_blank_value(self, tmp_path: Path, line: str) -> None:
        assert self.codex(tmp_path).progress_tool_name(line) == ""
        assert self.gemini(tmp_path).progress_tool_name(line) == ""

    def test_claude_is_not_a_stdout_streaming_target(self, tmp_path: Path) -> None:
        """A hook process writes claude's progress log, so also reading stdout would record each
        call twice.
        """
        assert ClaudeEngine(claude_profile(tmp_path), SETTINGS).streams_progress is False
        assert self.codex(tmp_path).streams_progress is True
        assert self.gemini(tmp_path).streams_progress is True


class TestRunnerWritesProgressLogAsStream:
    def test_writes_tool_names_to_the_progress_log_one_per_line(self, tmp_path: Path) -> None:
        engine = CodexEngine(profile_with({"type": "codex", "binary": "codex", "model": "gpt-5"},
                                          tmp_path=tmp_path), SETTINGS)
        log = tmp_path / "progress.jsonl"
        events = [
            json.dumps({"type": "thread.started", "thread_id": "t1"}),
            json.dumps({"type": "item.started", "item": {"type": "command_execution"}}),
            json.dumps({"type": "item.started", "item": {"type": "web_search"}}),
            json.dumps({"type": "item.completed",
                        "item": {"type": "agent_message", "text": "답"}}),
        ]

        def fake_subprocess(cmd, cwd, timeout, env=None, on_stdout_line=None):
            assert on_stdout_line is not None
            for event in events:
                on_stdout_line(event + "\n")
            return FakeCompleted(stdout="\n".join(events), returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=pass_policy())
        resp = runner.run(engine, request(progress_log=log, model="gpt-5"))
        assert resp.ok is True
        written = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        assert written == [{"tool": "command_execution"}, {"tool": "web_search"},
                           {"tool": "agent_message"}]

    def test_without_a_progress_log_streaming_is_not_hooked(self, tmp_path: Path) -> None:
        """With progress display off there is nowhere to write, so stdout is not tapped."""
        engine = CodexEngine(profile_with({"type": "codex", "binary": "codex", "model": "gpt-5"},
                                          tmp_path=tmp_path), SETTINGS)
        received_item: list[Any] = []

        def fake_subprocess(cmd, cwd, timeout, env=None, **kwargs):
            received_item.append(kwargs)
            return FakeCompleted(stdout=json.dumps(
                {"type": "item.completed", "item": {"type": "agent_message", "text": "답"}}),
                returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=pass_policy())
        runner.run(engine, request(progress_log=None, model="gpt-5"))
        assert received_item == [{}]

    def test_not_attached_to_engine_that_does_not_stream(self, tmp_path: Path) -> None:
        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        received_item: list[Any] = []

        def fake_subprocess(cmd, cwd, timeout, env=None, **kwargs):
            received_item.append(kwargs)
            return FakeCompleted(stdout="답변", returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=pass_policy())
        runner.run(engine, request(progress_log=tmp_path / "p.jsonl"))
        assert received_item == [{}]

    def test_execution_continues_even_if_the_progress_log_cannot_be_written(self, tmp_path: Path) -> None:
        """Progress display is auxiliary: an unwritable line is dropped and the answer still goes out."""
        engine = CodexEngine(profile_with({"type": "codex", "binary": "codex", "model": "gpt-5"},
                                          tmp_path=tmp_path), SETTINGS)
        answer = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "답"}})

        def fake_subprocess(cmd, cwd, timeout, env=None, on_stdout_line=None):
            assert on_stdout_line is not None
            on_stdout_line(json.dumps({"type": "item.started", "item": {"type": "web_search"}}) + "\n")
            return FakeCompleted(stdout=answer, returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=pass_policy())
        # The directory does not exist, so the append fails.
        resp = runner.run(engine, request(progress_log=tmp_path / "없는자리" / "p.jsonl", model="gpt-5"))
        assert resp.ok is True
        assert resp.body == "답"


class TestAlsoMarksSpanWhereGeminiWritesAnswer:
    """A long stretch of writing an answer without calling a tool showed no progress at all.

    codex already reports that stretch as agent_message, so the two are matched.
    """

    def engine(self, tmp_path: Path) -> GeminiEngine:
        return GeminiEngine(gemini_profile(tmp_path), SETTINGS)

    def line_text(self, step: dict[str, Any]) -> str:
        return json.dumps({"event": "step_update", "step_update": step})

    def test_emits_agent_response_step(self, tmp_path: Path) -> None:
        line = self.line_text({"step_type": "agent_response", "text_delta": "답의 한 조각"})
        assert self.engine(tmp_path).progress_tool_name(line) == "agent_response"

    def test_a_tool_step_is_the_tool_name_as_is(self, tmp_path: Path) -> None:
        """Adding the answer-writing step must not shadow the tool-name path."""
        line = self.line_text({"step_type": "tool", "tool_name": "run_command"})
        assert self.engine(tmp_path).progress_tool_name(line) == "run_command"

    def test_an_unknown_step_is_not_emitted(self, tmp_path: Path) -> None:
        line = self.line_text({"step_type": "plan", "text_delta": "..."})
        assert self.engine(tmp_path).progress_tool_name(line) == ""


class TestGeminiStreamingOutput:
    """Progress steps have to arrive while events run, and --output-format json only emits one blob
    at the end. stream-json carries the same payload in a final result event.
    """

    def engine(self, tmp_path: Path) -> GeminiEngine:
        return GeminiEngine(gemini_profile(tmp_path), SETTINGS)

    def success_payload(self) -> dict[str, Any]:
        return {
            "conversation_id": "c1", "status": "SUCCESS", "response": "답",
            "duration_seconds": 2.0, "num_turns": 1,
            "usage": {"input_tokens": 5, "output_tokens": 6},
        }

    def stream(self, payload: dict[str, Any]) -> str:
        lines = [
            json.dumps({"event": "init", "init": {"conversation_id": "c1", "tools": ["run_command"]}}),
            json.dumps({"event": "step_update",
                        "step_update": {"step_type": "tool", "tool_name": "run_command"}}),
            json.dumps({"event": "result", "result": payload}),
        ]
        return "\n".join(lines) + "\n"

    def test_the_command_uses_stream_json(self, tmp_path: Path) -> None:
        cmd = self.engine(tmp_path).build_command(request(model="gemini-3.8-flash"))
        assert cmd[cmd.index("--output-format") + 1] == "stream-json"

    def test_reads_the_answer_from_the_result_event(self, tmp_path: Path) -> None:
        resp = self.engine(tmp_path).parse(self.stream(self.success_payload()), "", 0)
        assert resp.ok is True
        assert resp.body == "답"
        assert resp.session_id == "c1"
        assert resp.turns == 1
        assert resp.usage is not None and resp.usage.input_tokens == 5
        assert resp.elapsed == 2.0
        assert resp.elapsed_source == "engine"

    def test_failure_in_the_result_event_is_also_read_as_is(self, tmp_path: Path) -> None:
        payload = {"conversation_id": "", "status": "ERROR", "response": "", "error": "모델 없음"}
        resp = self.engine(tmp_path).parse(self.stream(payload), "", 1)
        assert resp.ok is False
        assert resp.failure_reason == "is_error"
        assert resp.body == "모델 없음"

    def test_keeps_reading_even_a_single_chunk_json(self, tmp_path: Path) -> None:
        """Fallback: the answer must still come out if stream-json stops being available."""
        resp = self.engine(tmp_path).parse(json.dumps(self.success_payload()), "", 0)
        assert resp.ok is True
        assert resp.body == "답"

    def test_without_result_event_it_is_a_form_failure(self, tmp_path: Path) -> None:
        """Output truncated mid-run: reading progress events alone as success would send an empty answer."""
        partial = json.dumps({"event": "step_update",
                              "step_update": {"step_type": "tool", "tool_name": "run_command"}}) + "\n"
        resp = self.engine(tmp_path).parse(partial, "", 0)
        assert resp.ok is False
        assert resp.failure_reason == "bad_json"

    def test_it_uses_the_last_result_event(self, tmp_path: Path) -> None:
        first = {"conversation_id": "c0", "status": "ERROR", "response": "", "error": "옛것"}
        text = self.stream(first) + json.dumps(
            {"event": "result", "result": self.success_payload()}) + "\n"
        resp = self.engine(tmp_path).parse(text, "", 0)
        assert resp.ok is True
        assert resp.body == "답"


class TestReadsActuallyRunModel:
    """The claude result event has no `model` key, only the per-model usage table modelUsage, so the
    model that ran is the entry with the most output tokens.
    """

    def _payload(self, **extra: Any) -> dict[str, Any]:
        return {"result": "답", "session_id": "s1", "is_error": False, **extra}

    def test_picks_from_modelusage(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = self._payload(modelUsage={"claude-sonnet-5": {"outputTokens": 4}})
        assert engine.parse(json.dumps(payload), "", 0).model_actual == "claude-sonnet-5"

    def test_multiple_models_picks_one_with_most_output_tokens(self, tmp_path: Path) -> None:
        """Changing model inside a resumed session puts both entries in the table."""
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = self._payload(modelUsage={
            "claude-haiku-4-5": {"outputTokens": 3},
            "claude-opus-5": {"outputTokens": 90},
        })
        assert engine.parse(json.dumps(payload), "", 0).model_actual == "claude-opus-5"

    def test_none_when_there_is_no_table(self, tmp_path: Path) -> None:
        """Filling in the requested model would make "it matched" and "it was unknown" identical in
        the record forever.
        """
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        assert engine.parse(json.dumps(self._payload()), "", 0).model_actual is None
        assert engine.parse(json.dumps(self._payload(modelUsage={})), "", 0).model_actual is None

    def test_none_when_table_is_not_a_dict(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = self._payload(modelUsage=["claude-sonnet-5"])
        assert engine.parse(json.dumps(payload), "", 0).model_actual is None

    def test_an_item_whose_value_is_not_a_dict_is_tolerated(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = self._payload(modelUsage={"a": None, "b": {"outputTokens": 1}})
        assert engine.parse(json.dumps(payload), "", 0).model_actual == "b"

    def test_it_is_the_one_even_with_0_tokens_when_there_is_only_one(self, tmp_path: Path) -> None:
        """Appearing in the table is itself the record that the model ran."""
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = self._payload(modelUsage={"claude-opus-5": {}})
        assert engine.parse(json.dumps(payload), "", 0).model_actual == "claude-opus-5"

    def test_several_with_max_zero_is_none(self, tmp_path: Path) -> None:
        """The data cannot tell which one answered, and picking by insertion order would record a
        wrong value as certain.
        """
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = self._payload(modelUsage={"a": {}, "b": {"outputTokens": 0}})
        assert engine.parse(json.dumps(payload), "", 0).model_actual is None

    def test_tied_max_gives_none(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = self._payload(modelUsage={
            "a": {"outputTokens": 5}, "b": {"outputTokens": 5},
        })
        assert engine.parse(json.dumps(payload), "", 0).model_actual is None

    def test_non_numeric_token_does_not_break_request(self, tmp_path: Path) -> None:
        """The table comes from the CLI, so raising here would lose a response that already arrived."""
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = self._payload(modelUsage={
            "a": {"outputTokens": "unknown"}, "b": {"outputTokens": 2},
        })
        resp = engine.parse(json.dumps(payload), "", 0)
        assert resp.ok is True
        assert resp.model_actual == "b"


class TestRunnerAlsoStampsRequestModel:
    """A caller that does not hold the engine cannot resolve the requested model and would put the
    actual model in the requested column, so the runner stamps it once alongside the engine name.
    """

    def _executor(self, stdout: str = "답변") -> Any:
        def fake_subprocess(cmd, cwd, timeout, env=None):
            return FakeCompleted(stdout=stdout, returncode=0)

        return EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=pass_policy())

    def test_requested_model_is_carried_in_response(self, tmp_path: Path) -> None:
        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        resp = self._executor().run(engine, request(model="claude-opus-5"))
        assert resp.model_asked == "claude-opus-5"

    def test_empty_request_carries_engine_chosen_model(self, tmp_path: Path) -> None:
        """What the runner fills in is what actually ran; recording the caller's empty value would
        leave the model column blank.
        """
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        resp = self._executor('{"result": "답", "is_error": false}').run(engine, request(model=""))
        assert resp.model_asked == engine.spec.model

    def test_timeout_response_also_carries_it(self, tmp_path: Path) -> None:
        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)

        def fake_subprocess(cmd, cwd, timeout, env=None):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=pass_policy())
        resp = runner.run(engine, request(model="claude-opus-5"))
        assert resp.model_asked == "claude-opus-5"


class TestTellsShellEnginesTheOutsideWriteMeans:
    """codex and gemini always have a shell attached, so the model assumes curl can do anything and
    answers accordingly; when the sandbox blocks writes it fails at name resolution instead.

    claude does not have this problem because its tool list is the permission.
    """

    def _codex(self, tmp_path: Path, **options: Any) -> CodexEngine:
        return CodexEngine(
            profile_with(
                {"type": "codex", "binary": "codex", "model": "gpt-5", "options": options},
                tmp_path=tmp_path,
            ),
            SETTINGS,
        )

    def test_claude_is_not_attached(self, tmp_path: Path) -> None:
        """The tool list is the permission, so claude never attempts what it does not have."""
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        assert engine.write_paths_note(request()) == ""

    def test_attaches_if_sandbox_blocks_writing(self, tmp_path: Path) -> None:
        note = self._codex(tmp_path, sandbox="read-only").write_paths_note(request())
        assert "셸" in note and "curl" in note

    def test_does_not_attach_if_sandbox_does_not_block(self, tmp_path: Path) -> None:
        """Claiming a block that never happens would stop work that is actually allowed."""
        engine = self._codex(tmp_path, sandbox="danger-full-access")
        assert engine.write_paths_note(request(tools=ToolSelection.unrestricted())) == ""

    def test_writes_tools_allowed_this_turn(self, tmp_path: Path) -> None:
        note = self._codex(tmp_path, sandbox="read-only").write_paths_note(
            request(tools=ToolSelection.allow(["mcp__x__post", "Read"]))
        )
        assert "mcp__x__post" in note

    def test_states_absence_if_there_is_no_tool(self, tmp_path: Path) -> None:
        note = self._codex(tmp_path, sandbox="read-only").write_paths_note(
            request(tools=ToolSelection.forbid_all())
        )
        assert "없다" in note

    def test_without_a_limit_the_attached_servers_are_listed(self, tmp_path: Path) -> None:
        """Server names are read from the profile rather than hard-coded."""
        profile = profile_with(
            {"type": "codex", "binary": "codex", "model": "gpt-5",
             "options": {"sandbox": "read-only"}},
            tmp_path=tmp_path,
            mcp_servers={"jira": {"command": "jira-mcp"}},
        )
        note = CodexEngine(profile, SETTINGS).write_paths_note(
            request(tools=ToolSelection.unrestricted())
        )
        assert "jira" in note

    def test_pins_promise_and_execution_so_they_do_not_diverge(self, tmp_path: Path) -> None:
        note = self._codex(tmp_path, sandbox="read-only").write_paths_note(request())
        assert "도구 응답" in note

    def test_gemini_has_no_isolation_so_it_is_not_attached(self, tmp_path: Path) -> None:
        """agy has no --sandbox and runs only with --dangerously-skip-permissions,
        so a profile sandbox never reaches the command and announcing a block would be false.
        """
        engine = GeminiEngine(gemini_profile(tmp_path, options={"sandbox": "read-only"}), SETTINGS)
        assert engine.write_paths_note(request()) == ""

    def test_the_same_sentence_is_carried_in_gemini_assembly_too(self, tmp_path: Path) -> None:
        """Keeps one copy of the wording for the day isolation is turned on."""

        class isolated_gemini(GeminiEngine):
            def blocks_outbound_writes(self, request: EngineRequest) -> bool:
                return True

        engine = isolated_gemini(gemini_profile(tmp_path), SETTINGS)
        assert "curl" in " ".join(engine.build_command(request()))
        assert engine.write_paths_note(request()) == self._codex(
            tmp_path, sandbox="read-only"
        ).write_paths_note(request())

    def test_does_not_attach_if_the_network_is_open(self, tmp_path: Path) -> None:
        """workspace-write reaches outward once the profile opens network, so claiming a block would
        stop work that is allowed.
        """
        engine = self._codex(tmp_path, sandbox="workspace-write", network=True)
        assert engine.write_paths_note(request(tools=ToolSelection.unrestricted())) == ""

    def test_workspace_write_is_blocked_by_default(self, tmp_path: Path) -> None:
        engine = self._codex(tmp_path, sandbox="workspace-write")
        assert "curl" in engine.write_paths_note(request())

    def test_read_only_stays_blocked_even_if_network_opened(self, tmp_path: Path) -> None:
        """The network_access key only applies to the workspace-write sandbox."""
        engine = self._codex(tmp_path, sandbox="read-only", network=True)
        assert "curl" in engine.write_paths_note(request())

    def test_a_disabled_server_is_not_in_the_list(self, tmp_path: Path) -> None:
        profile = profile_with(
            {"type": "codex", "binary": "codex", "model": "gpt-5",
             "options": {"sandbox": "read-only"}},
            tmp_path=tmp_path,
            mcp_servers={"jira": {"command": "jira-mcp"},
                         "old": {"command": "old-mcp", "disabled": True}},
        )
        note = CodexEngine(profile, SETTINGS).write_paths_note(
            request(tools=ToolSelection.unrestricted())
        )
        assert "jira" in note and "old" not in note

    def test_is_also_loaded_on_continuing_turn(self, tmp_path: Path) -> None:
        """codex cannot change developer_instructions on resume, so instructions go in the prompt;
        leaving the note out of it dropped the notice from the second message of a thread on.
        """
        engine = self._codex(tmp_path, sandbox="read-only")
        cmd = engine.build_command(request(resume=True, session_id="S1"))
        assert "curl" in cmd[-1]

    def test_bytes_of_continuing_turn_are_caught_in_footprint(self, tmp_path: Path) -> None:
        """Bytes that are actually sent but not counted make the budget look smaller than it is."""
        built_request = request(resume=True, session_id="S1", tools=ToolSelection.unrestricted())
        blocked_side = self._codex(tmp_path, sandbox="read-only")
        open_side = self._codex(tmp_path, sandbox="danger-full-access")
        difference = (
            blocked_side.footprint_for(built_request).adapter_added_bytes
            - open_side.footprint_for(built_request).adapter_added_bytes
        )
        assert difference == len(blocked_side.write_paths_note(built_request).encode())

    def test_goes_into_system_guideline(self, tmp_path: Path) -> None:
        """Building the note and putting it in the prompt are two different things."""
        engine = self._codex(tmp_path, sandbox="read-only")
        attached_item = engine._session_path_note(request())
        assert "curl" in attached_item


class TestOverlayDenyShrinkJudgedByMergedResult:
    """Judging per file would block a legitimate narrowing.

    Emptying deny in the overlay while the common file still denies is something an operator may do,
    and the turn still runs with the common deny. Remembering each file separately would treat that
    as an exception.
    """

    @staticmethod
    def common(profile, content: dict) -> None:
        TestClaudeEngineBuildCommand.writes_default_settings(profile, content)

    @staticmethod
    def overlay(profile, level: str, content: dict) -> None:
        TestClaudeEngineBuildCommand.uses_overlay(profile, level, content)

    def test_emptying_the_overlay_deny_still_passes_if_it_remains_in_common(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        self.common(profile, {"permissions": {"deny": ["공통"]}})
        self.overlay(profile, "general", {"permissions": {"deny": ["일반만"]}})
        engine = ClaudeEngine(profile, SETTINGS)
        engine.build_command(request(trust_level=TrustLevel.GENERAL))

        self.overlay(profile, "general", {"permissions": {"deny": []}})
        cmd = engine.build_command(request(trust_level=TrustLevel.GENERAL))
        assert json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"] == ["공통"]

    def test_an_empty_deny_in_the_merge_result_is_a_config_error(self, tmp_path: Path) -> None:
        """That is not narrowing but removal: a turn with no deny at all must be stopped."""
        profile = claude_profile(tmp_path)
        self.common(profile, {"permissions": {"deny": ["공통"]}})
        self.overlay(profile, "general", {"permissions": {"deny": ["일반만"]}})
        engine = ClaudeEngine(profile, SETTINGS)
        engine.build_command(request(trust_level=TrustLevel.GENERAL))

        self.common(profile, {"permissions": {"deny": []}})
        self.overlay(profile, "general", {"permissions": {"deny": []}})
        with pytest.raises(ConfigError, match="deny"):
            engine.build_command(request(trust_level=TrustLevel.GENERAL))

    def test_remembers_separately_per_trust_level(self, tmp_path: Path) -> None:
        """A merge result is a different document per trust level, so a general request must not
        become an exception when only owner carries deny.
        """
        profile = claude_profile(tmp_path)
        self.common(profile, {"env": {"A": "1"}})
        self.overlay(profile, "owner", {"permissions": {"deny": ["소유자만"]}})
        engine = ClaudeEngine(profile, SETTINGS)
        engine.build_command(request(trust_level=TrustLevel.OWNER))
        cmd = engine.build_command(request(trust_level=TrustLevel.GENERAL))
        assert "--settings" in cmd

    def test_vanished_file_is_still_rejected(self, tmp_path: Path) -> None:
        """Moving the verdict to the merge result keeps the missing-file verdict per file."""
        profile = claude_profile(tmp_path)
        self.common(profile, {"permissions": {"deny": ["공통"]}})
        engine = ClaudeEngine(profile, SETTINGS)
        engine.build_command(request(trust_level=TrustLevel.GENERAL))
        profile.paths.engine_settings("claude").unlink()
        with pytest.raises(ConfigError, match="사라"):
            engine.build_command(request(trust_level=TrustLevel.GENERAL))


class ConfigErrorEngine(RecordingEngine):
    """Engine double that cannot build a command because its settings are unreadable."""

    name = "설정오류"

    def build_command(self, request: EngineRequest) -> list[str]:
        raise ConfigError("settings 파일이 사라졌습니다 : /없다.json")


class PrepareErrorEngine(RecordingEngine):
    name = "준비오류"

    def prepare(self, request: EngineRequest) -> None:
        raise ConfigError("설정 파일을 쓰지 못했습니다")


class TestSettingsExceptionBecomesResponse:
    """build_command sat outside the try, so a ConfigError went straight through the runner.

    Without a response neither the switch decision nor any user-facing message runs.
    """

    def _runner(self):
        def fake_subprocess(cmd, cwd, timeout, env=None):
            raise AssertionError("명령을 못 만들었는데 실행했다")

        return EngineRunner(SETTINGS, subprocess_runner=fake_subprocess,
                            environment_policy=pass_policy())

    def test_a_config_error_in_command_assembly_becomes_a_failure_response(self, tmp_path: Path) -> None:
        engine = ConfigErrorEngine(claude_profile(tmp_path), SETTINGS)
        resp = self._runner().run(engine, request())
        assert resp.ok is False
        assert resp.failure_reason == "engine_config"

    def test_a_configerror_in_the_preparation_step_also_becomes_a_failure_response(self, tmp_path: Path) -> None:
        engine = PrepareErrorEngine(claude_profile(tmp_path), SETTINGS)
        resp = self._runner().run(engine, request())
        assert resp.failure_reason == "engine_config"

    def test_cause_is_in_phrase_shown_to_human(self, tmp_path: Path) -> None:
        """The answer must say which file the operator has to restore."""
        engine = ConfigErrorEngine(claude_profile(tmp_path), SETTINGS)
        resp = self._runner().run(engine, request())
        assert resp.user_facing is True
        assert "없다.json" in resp.body

    def test_records_which_engine_was_blocked(self, tmp_path: Path) -> None:
        engine = ConfigErrorEngine(claude_profile(tmp_path), SETTINGS)
        resp = self._runner().run(engine, request())
        assert resp.engine == "설정오류"

    def test_config_error_does_not_switch_engine(self, tmp_path: Path) -> None:
        """Switching is only for states that need time to clear, like limits and auth; settling on
        the secondary over a fixable config error would hide that error.
        """
        profile = codex_profile(tmp_path)
        primary = named(ConfigErrorEngine, "claude")(profile, SETTINGS)
        secondary = named(RecordingEngine, "codex")(profile, SETTINGS)
        switcher = EngineSwitcher(tmp_path / "engine_state.json")

        def fake_subprocess(cmd, cwd, timeout, env=None):
            return FakeCompleted(stdout="2차 답", returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess,
                              environment_policy=pass_policy())
        fallback = FallbackEngine(primary, secondary, switcher, runner)

        resp = fallback.run(request())
        assert resp.failure_reason == "engine_config"
        assert switcher.load() == {}
        assert secondary.built == []


    def test_config_error_from_environment_policy_lookup_also_becomes_a_failure_response(self, tmp_path: Path) -> None:
        """environment_policy() is called outside the try that wraps prepare/build_command, so an
        unregistered engine name let a ConfigError through the runner from here.
        """
        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)

        def fake_subprocess(cmd, cwd, timeout, env=None):
            raise AssertionError("정책을 못 구했는데 실행했다")

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess)
        resp = runner.run(engine, request())

        assert resp.ok is False
        assert resp.failure_reason == "engine_config"


class TestEngineStateInitializationEntryPoint:
    """Rebuilding Application inside one process leaves the earlier reads cached, so the engine side
    exposes a reset entry point.
    """

    def test_reset_empties_the_reading_record(self, tmp_path: Path) -> None:
        from slack_cli_agent.engine.claude_settings import load_settings_file
        from slack_cli_agent.engine.lifecycle import reset_engine_state

        path = tmp_path / "s.json"
        path.write_text('{"permissions": {"deny": ["Bash"]}}', encoding="utf-8")
        load_settings_file(path)
        path.unlink()
        reset_engine_state()
        assert load_settings_file(path) == {}

    def test_reset_also_clears_merge_verdict_memory(self, tmp_path: Path) -> None:
        from slack_cli_agent.engine.lifecycle import reset_engine_state

        profile = claude_profile(tmp_path)
        TestClaudeEngineBuildCommand.writes_default_settings(
            profile, {"permissions": {"deny": ["공통"]}}
        )
        engine = ClaudeEngine(profile, SETTINGS)
        engine.build_command(request(trust_level=TrustLevel.GENERAL))
        TestClaudeEngineBuildCommand.writes_default_settings(profile, {"env": {"A": "1"}})
        reset_engine_state()
        assert "--settings" in engine.build_command(request(trust_level=TrustLevel.GENERAL))


class TestGuaranteeLookupMustNameMcpServer:
    """Without the servers claude reports an exact allowlist, but a real request may be scoped per
    server, so the answer would overstate the restriction.
    """

    def test_rejects_if_server_not_passed(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        with pytest.raises(TypeError):
            ClaudeEngine.configured_capabilities(profile.primary_engine)  # type: ignore[call-arg]

    def test_codex_has_the_same_contract_too(self, tmp_path: Path) -> None:
        profile = codex_profile(tmp_path)
        with pytest.raises(TypeError):
            CodexEngine.configured_capabilities(profile.primary_engine)  # type: ignore[call-arg]

    def test_accepts_empty_dict_as_explicit_absence(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        assurance = ClaudeEngine.configured_capabilities(profile.primary_engine, {})
        assert assurance.tool_restriction is ToolRestriction.EXACT_ALLOWLIST


class TestPerModelUsageTablePreserved:
    """model_actual keeps one model only, which dropped the tokens and cost of an advisor model from
    the audit record, so the whole table rides on the response.
    """

    def _payload(self, **extra: Any) -> dict[str, Any]:
        return {"result": "답", "session_id": "s1", "is_error": False, **extra}

    def test_all_rows_and_costs_are_carried_down_to_the_advisor_model(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = self._payload(modelUsage={
            "claude-sonnet-5-5": {"inputTokens": 10, "outputTokens": 200,
                                  "cacheReadInputTokens": 3000,
                                  "cacheCreationInputTokens": 40, "costUSD": 0.12},
            "claude-opus-5-5": {"inputTokens": 5, "outputTokens": 900, "costUSD": 1.5},
        })
        table = engine.parse(json.dumps(payload), "", 0).model_usage
        assert table is not None
        assert set(table) == {"claude-sonnet-5-5", "claude-opus-5-5"}
        sonnet = table["claude-sonnet-5-5"]
        assert (sonnet.input_tokens, sonnet.output_tokens, sonnet.cache_read_tokens,
                sonnet.cache_creation_tokens, sonnet.cost_usd) == (10, 200, 3000, 40, 0.12)
        assert table["claude-opus-5-5"].cost_usd == 1.5

    def test_if_cost_absent_it_is_none_not_0(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = self._payload(modelUsage={"m": {"outputTokens": "x", "costUSD": "?"}})
        row = engine.parse(json.dumps(payload), "", 0).model_usage["m"]
        assert row.output_tokens == 0
        assert row.cost_usd is None

    def test_none_when_there_is_no_table(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        assert engine.parse(json.dumps(self._payload()), "", 0).model_usage is None
        bad = self._payload(modelUsage={"a": None})
        assert engine.parse(json.dumps(bad), "", 0).model_usage is None

    def test_failed_execution_is_also_loaded(self, tmp_path: Path) -> None:
        """A failed turn still spends tokens."""
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = {"is_error": True, "subtype": "error_max_turns", "session_id": "s1",
                   "modelUsage": {"m": {"outputTokens": 7, "costUSD": 0.01}}}
        resp = engine.parse(json.dumps(payload), "", 1)
        assert resp.ok is False
        assert resp.model_usage["m"].output_tokens == 7
        empty = engine.parse(json.dumps(self._payload(result="", modelUsage={"m": {}})), "", 0)
        assert empty.ok is False and "m" in empty.model_usage
