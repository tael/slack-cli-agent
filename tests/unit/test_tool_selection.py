"""A request's tool access has three states: unrestricted, allowlist, forbid-all.

An empty list cannot mean both "no limit" and "all tools forbidden".

claude empties its tool set with --disallowedTools=*; name-based denial also beats
user settings allow. codex and gemini have no equivalent.
"""

from __future__ import annotations

import pytest

from slack_cli_agent.engine.capability import ToolRestriction
from slack_cli_agent.engine.tool_selection import ToolAccess, ToolSelection


class TestDistinguishesThreeStates:
    def test_default_is_no_restriction(self) -> None:
        selection = ToolSelection()
        assert selection.access is ToolAccess.UNRESTRICTED
        assert selection.names == ()

    def test_allowlist_carries_names(self) -> None:
        selection = ToolSelection.allow(["Read", "Grep"])
        assert selection.access is ToolAccess.ALLOWLIST
        assert selection.names == ("Read", "Grep")

    def test_prohibiting_all_has_no_name(self) -> None:
        selection = ToolSelection.forbid_all()
        assert selection.access is ToolAccess.FORBIDDEN
        assert selection.names == ()

    def test_rejects_empty_allowlist(self) -> None:
        """An empty list used to silently mean 'no restriction'; the caller must state which is intended."""
        with pytest.raises(ValueError, match="forbid_all"):
            ToolSelection.allow([])


class TestTranslatedToAxisLevel:

    @pytest.mark.parametrize(
        ("selection", "level"),
        [
            (ToolSelection(), ToolRestriction.NONE),
            (ToolSelection.allow(["Read"]), ToolRestriction.EXACT_ALLOWLIST),
            (ToolSelection.forbid_all(), ToolRestriction.ALL_FORBIDDEN),
        ],
    )
    def test_requirement_level(self, selection: ToolSelection, level: ToolRestriction) -> None:
        assert selection.restriction is level


class TestFullProhibitionIsStrongest:
    def test_is_above_the_allowlist(self) -> None:
        order = tuple(ToolRestriction)
        assert order.index(ToolRestriction.ALL_FORBIDDEN) > order.index(
            ToolRestriction.EXACT_ALLOWLIST
        )

    def test_engine_that_enforces_only_the_allowlist_is_caught_as_falling_short(self) -> None:
        from slack_cli_agent.engine.capability import EngineCapabilities, ExecutionRequirements

        requirement = ExecutionRequirements(tool_restriction=ToolRestriction.ALL_FORBIDDEN)
        actual = EngineCapabilities(tool_restriction=ToolRestriction.EXACT_ALLOWLIST)
        assert requirement.unmet(actual) == ("tool_restriction",)


class TestHowEnginesHandleToolProhibition:

    def _claude(self, tmp_path):
        from test_engine import claude_profile
        from test_engine_capability import SETTINGS

        from slack_cli_agent.engine.claude import ClaudeEngine

        return ClaudeEngine(claude_profile(tmp_path), SETTINGS)

    def test_claude_passes_argument_that_empties_tool_set(self, tmp_path) -> None:
        """Denying individual names can be bypassed via other tools; only the wildcard empties the tool set."""
        from test_engine import request

        cmd = self._claude(tmp_path).build_command(request(tools=ToolSelection.forbid_all()))
        assert "--disallowedTools" in cmd
        assert cmd[cmd.index("--disallowedTools") + 1] == "*"

    def test_claude_declares_everything_prohibited(self, tmp_path) -> None:
        from test_engine import request

        assurance = self._claude(tmp_path).capabilities_for(request(tools=ToolSelection.forbid_all()))
        assert assurance.tool_restriction is ToolRestriction.ALL_FORBIDDEN

    def test_codex_and_gemini_do_not_post_declaration(self, tmp_path) -> None:
        """codex --sandbox limits only the write scope and agy --sandbox only the terminal; nothing blocks tool use
        itself.
        """
        from test_engine import codex_profile, gemini_profile, request
        from test_engine_capability import SETTINGS

        from slack_cli_agent.engine.codex import CodexEngine
        from slack_cli_agent.engine.gemini import GeminiEngine

        forbid_all_request = request(tools=ToolSelection.forbid_all())
        codex = CodexEngine(codex_profile(tmp_path), SETTINGS)
        gemini = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        # codex runs a forbidden turn in a read-only sandbox, so it declares only up to COARSE_SANDBOX (it cannot block
        # tools, so not ALL_FORBIDDEN). agy is always NONE.
        assert codex.capabilities_for(forbid_all_request).tool_restriction is ToolRestriction.COARSE_SANDBOX
        assert gemini.capabilities_for(forbid_all_request).tool_restriction is ToolRestriction.NONE


class TestExecutionPolicyTranslatesProhibitionToRequirement:
    def test_prohibiting_all_requires_that_level(self) -> None:
        from slack_cli_agent.auth.execution_policy import ExecutionPolicy

        requirement = ExecutionPolicy().requirements_for(config=None, tools=ToolSelection.forbid_all())
        assert requirement.tool_restriction is ToolRestriction.ALL_FORBIDDEN

    def test_no_restriction_means_no_requirement(self) -> None:
        from slack_cli_agent.auth.execution_policy import ExecutionPolicy

        requirement = ExecutionPolicy().requirements_for(config=None, tools=ToolSelection())
        assert requirement.tool_restriction is None


class TestNameIsInRecord:
    def test_audit_phrase_exists(self) -> None:
        from slack_cli_agent.engine.runner import LEVEL_NAMES

        assert LEVEL_NAMES[ToolRestriction.ALL_FORBIDDEN] == "도구 전부 금지"


class TestNoContradictionEvenBypassingFactory:
    """frozen alone is not enough; the constructor and dataclasses.replace must also reject contradictions."""

    def test_rejects_when_it_is_an_allowlist_but_has_no_name(self) -> None:
        with pytest.raises(ValueError, match="forbid_all"):
            ToolSelection(access=ToolAccess.ALLOWLIST)

    def test_rejects_when_name_is_cited_under_prohibition(self) -> None:
        with pytest.raises(ValueError, match="이름"):
            ToolSelection(access=ToolAccess.FORBIDDEN, names=("Read",))

    def test_naming_a_tool_under_no_restriction_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="이름"):
            ToolSelection(names=("Read",))

    def test_replace_also_gets_the_same_check(self) -> None:
        import dataclasses

        with pytest.raises(ValueError):
            dataclasses.replace(ToolSelection.allow(["Read"]), names=())


class TestAxisMeaningPinned:
    """Requirement is an allowlist but the engine forbids everything: this is not flagged as unmet. The axis measures
    tightness, so a tighter engine satisfies a weaker requirement. Requirement and declaration come from the same
    ToolSelection, so a harmful combination cannot occur.
    """

    def test_claude_declaration_comes_from_request_selection(self, tmp_path) -> None:
        from test_engine import claude_profile, request
        from test_engine_capability import SETTINGS

        from slack_cli_agent.auth.execution_policy import ExecutionPolicy
        from slack_cli_agent.engine.claude import ClaudeEngine

        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        for selection in (ToolSelection.unrestricted(), ToolSelection.allow(["Read"]),
                    ToolSelection.forbid_all()):
            requirement = ExecutionPolicy().requirements_for(config=None, tools=selection)
            assurance = engine.capabilities_for(request(tools=selection))
            assert requirement.unmet(assurance) == ()
            assert assurance.tool_restriction is selection.restriction


class TestAllowlistArgNotPassedWhenForbidden:
    """Only --disallowedTools=* alone is known to work, so no empty allowlist is passed with it."""

    def test_no_allowedtools(self, tmp_path) -> None:
        from test_engine import claude_profile, request
        from test_engine_capability import SETTINGS

        from slack_cli_agent.engine.claude import ClaudeEngine

        cmd = ClaudeEngine(claude_profile(tmp_path), SETTINGS).build_command(
            request(tools=ToolSelection.forbid_all())
        )
        assert "--allowedTools" not in cmd

    def test_passes_along_when_it_is_an_allowlist(self, tmp_path) -> None:
        from test_engine import claude_profile, request
        from test_engine_capability import SETTINGS

        from slack_cli_agent.engine.claude import ClaudeEngine

        cmd = ClaudeEngine(claude_profile(tmp_path), SETTINGS).build_command(
            request(tools=ToolSelection.allow(["Read"]))
        )
        assert cmd[cmd.index("--allowedTools") + 1] == "Read"


class TestPolicyOutputTransferPointIsSingle:
    """If each caller converts policy names itself, only some guard against an empty list."""

    def test_allowlist_when_name_present(self) -> None:
        selection = ToolSelection.from_names(("Read", "Grep"))
        assert selection.access is ToolAccess.ALLOWLIST
        assert selection.names == ("Read", "Grep")

    def test_no_name_means_no_restriction(self) -> None:
        assert ToolSelection.from_names(()).access is ToolAccess.UNRESTRICTED

    def test_watch_path_does_not_blow_up_even_with_an_empty_list(self) -> None:
        import inspect

        from slack_cli_agent.core.wiring.watch import WatchWiring

        body = inspect.getsource(WatchWiring.run_check)
        assert "ToolSelection.allow(" not in body
        assert "from_names" in body


class TestEngineThatCannotEnforceIsToldInWords:
    """Only claude can empty its tool set; the other two must say so in the prompt."""

    def _request(self, **kw):
        from test_engine import request

        return request(**kw)

    def _engines(self, tmp_path):
        from test_engine import claude_profile, codex_profile, gemini_profile
        from test_engine_capability import SETTINGS

        from slack_cli_agent.engine.claude import ClaudeEngine
        from slack_cli_agent.engine.codex import CodexEngine
        from slack_cli_agent.engine.gemini import GeminiEngine

        return (ClaudeEngine(claude_profile(tmp_path), SETTINGS),
                CodexEngine(codex_profile(tmp_path), SETTINGS),
                GeminiEngine(gemini_profile(tmp_path), SETTINGS))

    def test_claude_does_not_convey_by_words(self, tmp_path) -> None:
        claude, _, _ = self._engines(tmp_path)
        assert claude.tool_ban_note(self._request(tools=ToolSelection.forbid_all())) == ""

    def test_codex_and_gemini_convey(self, tmp_path) -> None:
        _, codex, gemini = self._engines(tmp_path)
        forbid_all_request = self._request(tools=ToolSelection.forbid_all())
        for engine in (codex, gemini):
            assert "도구" in engine.tool_ban_note(forbid_all_request)

    def test_says_nothing_when_not_prohibited(self, tmp_path) -> None:
        _, codex, gemini = self._engines(tmp_path)
        for engine in (codex, gemini):
            for selection in (ToolSelection.unrestricted(), ToolSelection.allow(["Read"])):
                assert engine.tool_ban_note(self._request(tools=selection)) == ""

    def test_codex_conveys_via_turn_prompt(self, tmp_path) -> None:
        """developer_instructions is fixed at the session's first turn; putting the ban there would persist for the
        whole session and bind later turns that allow tools.
        """
        _, codex, _ = self._engines(tmp_path)
        cmd = codex.build_command(self._request(tools=ToolSelection.forbid_all()))
        assert "도구" in cmd[cmd.index("--") + 1]
        assert not any("도구를 하나도" in tok for tok in cmd[: cmd.index("--")])

    def test_codex_conveys_even_when_system_guideline_empty(self, tmp_path) -> None:
        """The review path runs with empty system instructions; if the ban rode on the instructions argument it would
        vanish there.
        """
        _, codex, _ = self._engines(tmp_path)
        cmd = codex.build_command(
            self._request(tools=ToolSelection.forbid_all(), system_prompt="")
        )
        assert "도구" in cmd[cmd.index("--") + 1]

    def test_codex_first_turn_prohibition_text_comes_before_input_marker(self, tmp_path) -> None:
        """After the marker comes the user input slot; a constraint placed after it reads as overridable by the input.
        """
        from slack_cli_agent.engine.base import UNTRUSTED_INPUT_MARK

        _, codex, _ = self._engines(tmp_path)
        prompt = codex.build_command(
            self._request(tools=ToolSelection.forbid_all())
        )[-1]
        assert prompt.index("도구를 하나도") < prompt.index(UNTRUSTED_INPUT_MARK)

    def test_codex_resumption_turn_prohibition_text_also_before_marker(self, tmp_path) -> None:
        from slack_cli_agent.engine.base import UNTRUSTED_INPUT_MARK

        _, codex, _ = self._engines(tmp_path)
        prompt = codex.build_command(
            self._request(tools=ToolSelection.forbid_all(), resume=True)
        )[-1]
        assert prompt.index("도구를 하나도") < prompt.index(UNTRUSTED_INPUT_MARK)

    def test_codex_transfer_amount_includes_those_bytes(self, tmp_path) -> None:
        """With empty system instructions the sent size used to be reset to 0; counting 0 after sending the ban text
        makes the audit figure wrong.
        """
        _, codex, _ = self._engines(tmp_path)
        for system_prompt in ("시스템 지침", ""):
            prohibition = self._request(tools=ToolSelection.forbid_all(), system_prompt=system_prompt)
            absence = self._request(tools=ToolSelection.unrestricted(), system_prompt=system_prompt)
            difference = (codex.footprint_for(prohibition).adapter_added_bytes
                    - codex.footprint_for(absence).adapter_added_bytes)
            assert difference > 0
            sent_item = codex.build_command(prohibition)[-1]
            unsent_item = codex.build_command(absence)[-1]
            # A forbidden turn runs read-only, so the note about outside write paths is also carried in
            # developer_instructions; those bytes are really sent too.
            guideline_diff = (len(codex._session_path_note(prohibition).encode("utf-8"))
                    - len(codex._session_path_note(absence).encode("utf-8")))
            assert difference == (len(sent_item.encode("utf-8")) - len(unsent_item.encode("utf-8"))
                          + guideline_diff)

    def test_states_that_prohibition_is_not_lifted_by_later_input(self, tmp_path) -> None:
        _, codex, _ = self._engines(tmp_path)
        assert "해제" in codex.tool_ban_note(self._request(tools=ToolSelection.forbid_all()))

    def test_codex_loaded_on_resumption_turn_too(self, tmp_path) -> None:
        """Resume re-sends the instructions as the prompt; if the ban is missing there it disappears from the second
        turn on.
        """
        _, codex, _ = self._engines(tmp_path)
        cmd = codex.build_command(self._request(tools=ToolSelection.forbid_all(), resume=True))
        assert any("도구" in tok for tok in cmd[cmd.index("--") :])

    def test_loaded_in_gemini_prompt(self, tmp_path) -> None:
        _, _, gemini = self._engines(tmp_path)
        cmd = gemini.build_command(self._request(tools=ToolSelection.forbid_all()))
        assert "도구" in cmd[cmd.index("-p") + 1]

    def test_those_bytes_enter_the_transfer_volume_calculation(self, tmp_path) -> None:
        _, _, gemini = self._engines(tmp_path)
        prohibition = self._request(tools=ToolSelection.forbid_all())
        absence = self._request(tools=ToolSelection.unrestricted())
        difference = (gemini.footprint_for(prohibition).adapter_added_bytes
                - gemini.footprint_for(absence).adapter_added_bytes)
        assert difference == len(gemini.tool_ban_note(prohibition).encode("utf-8"))


class TestAllowlistAppliedViaTools:
    """With only --allowedTools "Read", Bash still runs, even with
    --setting-sources project and empty permissions. Adding a deny removes the tool,
    so the settings are being read.

    The closing mechanism is --tools: with --tools "Read,Grep,Glob" a Write call fails
    with 'No such tool available'.
    """

    def cmd(self, tmp_path, selection):
        from test_engine import claude_profile, request
        from test_engine_capability import SETTINGS

        from slack_cli_agent.engine.claude import ClaudeEngine

        return ClaudeEngine(claude_profile(tmp_path), SETTINGS).build_command(
            request(tools=selection)
        )

    def tools_arg(self, cmd) -> str:
        return cmd[cmd.index("--tools") + 1]

    def test_attaches_only_allowed_names(self, tmp_path) -> None:
        cmd = self.cmd(tmp_path, ToolSelection.allow(["Read", "Grep", "Glob"]))
        assert self.tools_arg(cmd) == "Read,Grep,Glob"

    def test_passes_auto_approval_together(self, tmp_path) -> None:
        cmd = self.cmd(tmp_path, ToolSelection.allow(["Read", "Grep"]))
        assert cmd[cmd.index("--allowedTools") + 1] == "Read,Grep"

    def test_mcp_names_removed_from_tools(self, tmp_path) -> None:
        """--tools accepts only built-in tools; MCP names do not error but mean nothing there, so keep them on the
        approval side only.
        """
        cmd = self.cmd(tmp_path, ToolSelection.allow(["Read", "mcp__slack__channels_list"]))
        assert self.tools_arg(cmd) == "Read"
        assert cmd[cmd.index("--allowedTools") + 1] == "Read,mcp__slack__channels_list"

    def test_a_scoped_bash_goes_into_tools_under_the_bare_name(self, tmp_path) -> None:
        """--tools only takes built-in names; passing Bash(echo:*) makes claude disable Bash.

        The scope is kept by --allowedTools, and bare Bash is not approved, so dontAsk rejects other commands.
        """
        cmd = self.cmd(tmp_path, ToolSelection.allow(["Read", "Bash(echo:*)", "Bash(ls:*)"]))
        assert self.tools_arg(cmd) == "Read,Bash"
        assert cmd[cmd.index("--allowedTools") + 1] == "Read,Bash(echo:*),Bash(ls:*)"

    def test_allowing_only_mcp_empties_tools(self, tmp_path) -> None:
        """No built-in tool is allowed, so the empty value is right; omitting the argument opens all built-in tools."""
        cmd = self.cmd(tmp_path, ToolSelection.allow(["mcp__slack__channels_list"]))
        assert self.tools_arg(cmd) == ""

    def test_prohibiting_all_uses_a_single_wildcard(self, tmp_path) -> None:
        cmd = self.cmd(tmp_path, ToolSelection.forbid_all())
        assert cmd[cmd.index("--disallowedTools") + 1] == "*"
        assert "--tools" not in cmd

    def test_no_restriction_means_no_tool_argument(self, tmp_path) -> None:
        cmd = self.cmd(tmp_path, ToolSelection.unrestricted())
        assert "--tools" not in cmd
        assert "--disallowedTools" not in cmd
        assert "--allowedTools" not in cmd


class TestGlobalMcpServersNotAttached:
    """--strict-mcp-config must be passed even when the profile has no MCP servers.

    Otherwise every global server from the user's ~/.claude.json is loaded. Even with
    built-in tools closed by --tools, the model calls MCP tools instead; dontAsk only
    rejects them via approval rules, so an allowlist or settings allow would open them.
    """

    def cmd(self, tmp_path, tools=None, **kwargs):
        from test_engine import profile_with, request
        from test_engine_capability import SETTINGS

        from slack_cli_agent.engine.claude import ClaudeEngine

        profile = profile_with(
            {"type": "claude", "binary": "claude", "model": "claude-sonnet-5"},
            tmp_path=tmp_path,
            **kwargs,
        )
        overrides = {"tools": tools} if tools is not None else {}
        return ClaudeEngine(profile, SETTINGS).build_command(request(**overrides))

    def test_attaches_even_if_no_server(self, tmp_path) -> None:
        assert "--strict-mcp-config" in self.cmd(tmp_path)

    def test_attaches_only_that_if_server_present(self, tmp_path) -> None:
        cmd = self.cmd(
            tmp_path, tools=ToolSelection.allow(["Read", "mcp__jira__search"]),
            mcp_servers={"jira": {"command": "jira-mcp"}},
        )
        assert "--strict-mcp-config" in cmd
        assert "jira" in cmd[cmd.index("--mcp-config") + 1]

    def test_does_not_attach_config_argument_if_no_server(self, tmp_path) -> None:
        assert "--mcp-config" not in self.cmd(tmp_path)


class TestProfileMcpToolsClosedIfOutsideAllowlist:
    """--tools only covers built-in tools, so MCP tools of a profile server stay in the model's list.

    dontAsk rejects them at approval, but that is an approval rule: a name in
    --allowedTools or settings allow would open it, and the model still wastes turns trying.

    With only --tools "Read,Grep,Glob", global MCP tools are still listed; adding
    --disallowedTools "mcp__*" leaves only Glob, Grep and Read.
    """

    def cmd(self, tmp_path, names, **kwargs):
        from test_engine import profile_with, request
        from test_engine_capability import SETTINGS

        from slack_cli_agent.engine.claude import ClaudeEngine

        profile = profile_with(
            {"type": "claude", "binary": "claude", "model": "claude-sonnet-5"},
            tmp_path=tmp_path,
            **kwargs,
        )
        return ClaudeEngine(profile, SETTINGS).build_command(
            request(tools=ToolSelection.allow(names))
        )

    def denied(self, cmd) -> str | None:
        return cmd[cmd.index("--disallowedTools") + 1] if "--disallowedTools" in cmd else None

    def test_mcp_closed_wholesale_when_not_allowed(self, tmp_path) -> None:
        assert self.denied(self.cmd(tmp_path, ["Read", "Grep"])) == "mcp__*"

    def test_closes_even_if_server_attached(self, tmp_path) -> None:
        cmd = self.cmd(tmp_path, ["Read"], mcp_servers={"jira": {"command": "jira-mcp"}})
        assert self.denied(cmd) == "mcp__*"

    def test_keeps_only_allowed_servers_and_closes_the_other_servers(self, tmp_path) -> None:
        """Allowing one tool must not skip the blanket MCP block (fail-open); it can only narrow to server level.

        Closing a server wildcard removes only that server's tools, not a server whose name shares the prefix.
        """
        cmd = self.cmd(
            tmp_path, ["Read", "mcp__jira__jira_search"],
            mcp_servers={"jira": {"command": "jira-mcp"}, "github": {"command": "gh-mcp"}},
        )
        assert self.denied(cmd) == "mcp__github__*"

    def test_cannot_close_other_tools_inside_an_allowed_server(self, tmp_path) -> None:
        """Tools inside an allowed server are bounded by the approval list; a wildcard deny beats an
        allow of one name."""
        cmd = self.cmd(
            tmp_path, ["mcp__jira__jira_search"],
            mcp_servers={"jira": {"command": "jira-mcp"}},
        )
        assert self.denied(cmd) is None

    def test_closes_even_if_hyphen_in_server_name(self, tmp_path) -> None:
        cmd = self.cmd(
            tmp_path, ["mcp__jira__jira_search"],
            mcp_servers={"jira": {"command": "j"}, "local-rag": {"command": "r"}},
        )
        assert self.denied(cmd) == "mcp__local-rag__*"

    def test_closes_everything_even_when_allowing_a_server_not_in_the_profile(self, tmp_path) -> None:
        """If an allowed name matches no real server there is nothing to leave open. Computing only the complement would
        give an empty list and close nothing (fail-open).
        """
        cmd = self.cmd(tmp_path, ["Read", "mcp__ghost__x"])
        assert self.denied(cmd) == "mcp__*"

    def test_name_without_tool_portion_is_not_counted_as_allowance(self, tmp_path) -> None:
        """mcp__jira names neither a server nor a tool; reading it as a jira allow would open that whole server."""
        cmd = self.cmd(
            tmp_path, ["mcp__jira"],
            mcp_servers={"jira": {"command": "j"}},
        )
        assert self.denied(cmd) == "mcp__*"

    def test_splits_correctly_even_if_two_underscores_in_server_name(self, tmp_path) -> None:
        """Splitting the name from the left reads server foo__bar as foo; match against the profile's server names
        instead.
        """
        cmd = self.cmd(
            tmp_path, ["mcp__foo__bar__search"],
            mcp_servers={"foo__bar": {"command": "f"}, "other": {"command": "o"}},
        )
        assert self.denied(cmd) == "mcp__other__*"

    def test_a_disabled_server_is_not_regarded_as_opened(self, tmp_path) -> None:
        """A disabled server is not in --mcp-config, so nothing is attached; allowing its name leaves no server to open.
        """
        cmd = self.cmd(
            tmp_path, ["mcp__jira__x"],
            mcp_servers={"jira": {"command": "j", "disabled": True}, "gh": {"command": "g"}},
        )
        assert self.denied(cmd) == "mcp__*"

    def test_lists_all_servers_to_close_when_there_are_several(self, tmp_path) -> None:
        cmd = self.cmd(
            tmp_path, ["mcp__jira__x"],
            mcp_servers={"jira": {"command": "j"}, "b": {"command": "b"}, "a": {"command": "a"}},
        )
        assert self.denied(cmd) == "mcp__a__*,mcp__b__*"


class TestEngineThatCannotApplyAllowlistWritesItInWords:
    """codex and gemini cannot enforce an ALLOWLIST; only claude closes it via --tools.
    The prompt wording keeps all three engines treating the request the same way.

    The wording describes behavior, not tool names: codex has a single shell tool, so naming
    Read, Grep and Glob would mean nothing on that engine.
    """

    def engine(self, restriction):
        from test_engine import profile_with
        from test_engine_capability import SETTINGS

        from slack_cli_agent.engine.base import Engine
        from slack_cli_agent.engine.capability import EngineCapabilities

        class _Fake(Engine):
            name = "fake"
            capabilities = EngineCapabilities(tool_restriction=restriction)

            def build_command(self, request):
                return []

            def parse(self, stdout: str, stderr: str, returncode: int):
                raise NotImplementedError

            def new_session_id(self):
                return "s"

            def detect_usage_limit(self, response):
                return None

        profile = profile_with({"type": "claude", "binary": "x", "model": "m"})
        return _Fake(profile, SETTINGS)

    def note(self, restriction, **kwargs):
        from test_engine import request as make_request

        return self.engine(restriction).tool_allow_note(make_request(**kwargs))

    def test_writes_read_only_when_only_reading_allowed(self) -> None:
        note = self.note(ToolRestriction.NONE, tools=ToolSelection.allow(["Read", "Grep"]))
        assert "읽기" in note
        assert "쓰지 않는다" in note or "하지 않는다" in note

    def test_mixed_in_writes_list_what_was_allowed(self) -> None:
        note = self.note(ToolRestriction.NONE, tools=ToolSelection.allow(["Read", "Write"]))
        assert "Write" in note
        assert "Read" in note

    def test_states_that_it_does_not_follow_the_release_requirement(self) -> None:
        note = self.note(ToolRestriction.NONE, tools=ToolSelection.allow(["Read"]))
        assert "해제" in note

    def test_not_attached_to_engine_that_actually_hooks(self) -> None:
        note = self.note(
            ToolRestriction.EXACT_ALLOWLIST, tools=ToolSelection.allow(["Read"]),
        )
        assert note == ""

    def test_it_is_not_attached_to_a_request_without_restriction(self) -> None:
        assert self.note(ToolRestriction.NONE, tools=ToolSelection()) == ""

    def test_it_is_not_attached_when_all_are_prohibited(self) -> None:
        assert self.note(ToolRestriction.NONE, tools=ToolSelection.forbid_all()) == ""

    def test_this_phrase_enters_the_aggregate(self) -> None:
        from test_engine import request as make_request

        engine = self.engine(ToolRestriction.NONE)
        req = make_request(tools=ToolSelection.allow(["Read"]))
        assert engine.footprint_for(req).adapter_added_bytes >= len(
            engine.tool_allow_note(req).encode("utf-8")
        )


class TestAllowPhraseIncludedInActualCommand:
    """A fake engine cannot show where or how often the wording lands in the prompt. The ban wording pins both codex new
    and resume paths; the allow wording did not.
    """

    allowance = ("Read", "Write")
    phrase = "이번 턴에 쓸 수 있는 것은"
    prohibited_phrase = "도구를 하나도"

    def _request(self, **kw):
        from test_engine import request

        return request(tools=ToolSelection.allow(list(self.allowance)), **kw)

    def _engines(self, tmp_path):
        from test_engine import codex_profile, gemini_profile
        from test_engine_capability import SETTINGS

        from slack_cli_agent.engine.codex import CodexEngine
        from slack_cli_agent.engine.gemini import GeminiEngine

        return (CodexEngine(codex_profile(tmp_path, {"sandbox": "danger-full-access"}), SETTINGS),
                GeminiEngine(gemini_profile(tmp_path), SETTINGS))

    def _prompt(self, engine, tmp_path, *, resume: bool) -> str:
        return engine.build_command(self._request(resume=resume))[-1]

    @pytest.mark.parametrize("resume", [False, True])
    @pytest.mark.parametrize("slot", [0, 1])
    def test_allowance_phrase_is_carried_exactly_once(self, tmp_path, slot, resume) -> None:
        engine = self._engines(tmp_path)[slot]
        assert self._prompt(engine, tmp_path, resume=resume).count(self.phrase) == 1

    @pytest.mark.parametrize("resume", [False, True])
    @pytest.mark.parametrize("slot", [0, 1])
    def test_prohibition_phrase_does_not_go_out_together(self, tmp_path, slot, resume) -> None:
        engine = self._engines(tmp_path)[slot]
        assert self.prohibited_phrase not in self._prompt(engine, tmp_path, resume=resume)

    @pytest.mark.parametrize("resume", [False, True])
    @pytest.mark.parametrize("slot", [0, 1])
    def test_allowance_phrase_comes_before_the_input_marker(self, tmp_path, slot, resume) -> None:
        from slack_cli_agent.engine.base import UNTRUSTED_INPUT_MARK

        engine = self._engines(tmp_path)[slot]
        prompt = self._prompt(engine, tmp_path, resume=resume)
        assert prompt.index(self.phrase) < prompt.index(UNTRUSTED_INPUT_MARK)

    @pytest.mark.parametrize("resume", [False, True])
    @pytest.mark.parametrize("slot", [0, 1])
    def test_the_aggregate_equals_the_actually_increased_bytes(self, tmp_path, slot, resume) -> None:
        from test_engine import request

        from slack_cli_agent.auth.principal import TrustLevel

        # Both requests are owner requests. codex runs a non-owner allowlist turn read-only, which changes the write-
        # path note in developer_instructions versus an unrestricted request; that note is outside the prompt and not
        # the bytes compared here.
        engine = self._engines(tmp_path)[slot]
        loading_item = self._request(resume=resume, trust_level=TrustLevel.OWNER)
        unloaded_item = request(tools=ToolSelection.unrestricted(), resume=resume, trust_level=TrustLevel.OWNER)
        difference = (engine.footprint_for(loading_item).adapter_added_bytes
                - engine.footprint_for(unloaded_item).adapter_added_bytes)
        sent_item = engine.build_command(loading_item)[-1]
        unsent_item = engine.build_command(unloaded_item)[-1]
        assert difference == len(sent_item.encode("utf-8")) - len(unsent_item.encode("utf-8"))
