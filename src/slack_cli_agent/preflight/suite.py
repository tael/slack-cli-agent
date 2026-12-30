"""The standard check set, in one place.

Two copies drift: a check added here would not reach the gate, and the gate
would call a profile bootable that the command rejects. Result formatting
lives here for the same reason: a failure must read the same whether a person
ran the command or a service refused to start.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import TextIO

from ..config.profile import Profile
from ..plugin.loader import PluginLoader
from .check import CheckResult, PreflightCheck, PreflightContext
from .checks import (
    AgentFileCheck,
    ChannelSettingsReadableCheck,
    ChannelUnknownKeysCheck,
    ChannelUserToolsCheck,
    EngineBinaryCheck,
    EngineHomeCredentialCheck,
    EngineSettingsCheck,
    McpCredentialCheck,
    McpOwnDirCheck,
    McpServerCheck,
    OwnerSettingsInertCheck,
    ProfilePermissionCheck,
    ProfileUnknownKeysCheck,
    PromptFileCheck,
    ToolAllowlistEnforcementCheck,
    UsageCheckCommandCheck,
    WorkdirCheck,
)
from .code_checks import CompileCheck, CoreImportCheck, PluginAstCheck, SourceTreeCheck
from .integration_checks import (
    CodexConfigLoadCheck,
    DuplicateMcpSystemCheck,
    FullDiskAccessCheck,
    KeychainBackendCheck,
    McpScriptOwnershipCheck,
    PromptToolConsistencyCheck,
    ScriptCapabilityGradeCheck,
    SkillSymlinkCheck,
    SlackApiRegistrationCheck,
)
from .isolation_checks import EngineIdentityCheck, McpEngineCredentialsCheck, OauthTokenFileCheck
from .leftover_checks import AppleDoubleLeftoverCheck
from .model_checks import CodexModelListedCheck
from .runner import PreflightReport, PreflightRunner
from .skill_ids import SkillIdCheck

log = logging.getLogger(__name__)


class PreflightSuite:
    """Builds the standard checks and runs them against one profile.

    `required_prompts` and `extra_workdirs` come from the command's options;
    boot passes neither, which is the same set a bare `preflight` runs.
    """

    def __init__(
        self,
        required_prompts: Sequence[str] | None = None,
        extra_workdirs: Sequence[str] | None = None,
        *,
        checks: Sequence[PreflightCheck] | None = None,
        prompt_tool_promises: Mapping[str, Sequence[str]] | None = None,
        prompt_tool_base_tools: Sequence[str] = (),
        duplicate_mcp_groups: Mapping[str, Sequence[str]] | None = None,
        capability_scripts_dir: Path | None = None,
        capability_registry_file: Path | None = None,
        slack_api_source_files: Sequence[Path] = (),
        slack_api_registry_file: Path | None = None,
    ) -> None:
        # Injection point for tests that aren't about the gate: they swap the
        # check list and keep the real verdict and formatting.
        if checks is not None:
            self._checks: tuple[PreflightCheck, ...] = tuple(checks)
            return
        self._checks = (
            WorkdirCheck(extra_dirs=list(extra_workdirs or ())),
            EngineBinaryCheck(),
            EngineHomeCredentialCheck(),
            # fatal=False: the cache is the CLI's own list and may lag a new model.
            CodexModelListedCheck(),
            McpServerCheck(),
            McpOwnDirCheck(),
            # EngineSettingsCheck sets fatal per result: absent warns, broken stops boot.
            EngineSettingsCheck(),
            PromptFileCheck(required_names=list(required_prompts or ())),
            # fatal=False: a broken worker file fails only turns that carry subagents.
            AgentFileCheck(),
            # fatal=False: only meant to prevent a misread config, not to block boot.
            ChannelSettingsReadableCheck(),
            OwnerSettingsInertCheck(),
            # fatal=False: a chmod fixes it, taking the bot down does not.
            ProfilePermissionCheck(),
            # fatal=False: reported only, never deleted.
            AppleDoubleLeftoverCheck(),
            # A root bot without engine_run_as only warns; a run-as the host cannot honor stops boot.
            EngineIdentityCheck(),
            OauthTokenFileCheck(),
            McpEngineCredentialsCheck(),
            # fatal=False: using an engine the allowlist does not cover can be the operator's choice.
            ToolAllowlistEnforcementCheck(),
            UsageCheckCommandCheck(),
            # fatal=False: unset and a typo look the same.
            ProfileUnknownKeysCheck(),
            # fatal=False: plugins keep their own keys in extra.
            ChannelUnknownKeysCheck(),
            ChannelUserToolsCheck(),
            # An unresolved reference gives the MCP server empty credentials and only an auth failure; stop at boot.
            McpCredentialCheck(),
            # Without trying here first, a broken core passes as bootable,
            # dies, and launchd restarts it in a loop.
            CoreImportCheck(),
            # fatal=False: a failed remote lookup is only a warning.
            SourceTreeCheck(),
            # A syntax error makes ast.parse raise SyntaxError and PluginAstCheck skips it,
            # so the compile check must come before PluginAstCheck to catch it at boot.
            CompileCheck(),
            PluginAstCheck(),
            SkillSymlinkCheck(),
            SkillIdCheck(),
            CodexConfigLoadCheck(),
            McpScriptOwnershipCheck(),
            # fatal=False: full disk access only saves one permission prompt.
            FullDiskAccessCheck(),
            KeychainBackendCheck(),
            # The four checks below see nothing without organization knowledge.
            PromptToolConsistencyCheck(
                promises=prompt_tool_promises, base_tools=prompt_tool_base_tools
            ),
            DuplicateMcpSystemCheck(groups=duplicate_mcp_groups),
            ScriptCapabilityGradeCheck(
                scripts_dir=capability_scripts_dir,
                capabilities_file=capability_registry_file,
            ),
            SlackApiRegistrationCheck(
                source_files=slack_api_source_files,
                registry_file=slack_api_registry_file,
            ),
        )

    @property
    def checks(self) -> tuple[PreflightCheck, ...]:
        return self._checks

    def without_spawning(self) -> PreflightSuite:
        """Switches the MCP server check to its static form, which starts nothing."""
        self._checks = tuple(
            McpServerCheck(static_only=True) if isinstance(check, McpServerCheck) else check
            for check in self._checks
        )
        return self

    def run(self, profile: Profile) -> PreflightReport:
        checks = self._checks + self._plugin_checks(profile)
        return PreflightRunner(checks).run_all(PreflightContext(profile=profile))

    @staticmethod
    def _plugin_checks(profile: Profile) -> tuple[PreflightCheck, ...]:
        """What the profile's plugins add. A plugin that fails to load is
        PluginAstCheck's and the boot log's concern, not a check here."""
        if not profile.plugins:
            return ()
        plugins = PluginLoader().load(profile.plugins, profile).plugins
        return tuple(check for plugin in plugins for check in plugin.preflight_checks())

    def messages(self, report: PreflightReport) -> Iterator[tuple[CheckResult | None, str]]:
        """One line per check, then the verdict. Yielded rather than printed so
        the boot gate can put the same wording in a log at the right level,
        instead of reimplementing the format. The paired result is None on the
        verdict line.
        """
        names = report.names or tuple(check.name for check in self._checks)
        for name, result in zip(names, report.results, strict=True):
            if result.ok:
                mark = "통과"
            elif result.fatal:
                mark = "실패"
            else:
                mark = "경고"
            yield result, f"[{mark}] {name} : {result.detail}"
        yield None, "기동 가능" if report.bootable else "기동 불가"

    def report_to(self, report: PreflightReport, stdout: TextIO) -> None:
        for result, line in self.messages(report):
            print(line, file=stdout)
            # Warnings and failures also go to the log: stdout alone is lost
            # under launchd, so a warning that stays true for days was never seen.
            if result is not None and not result.ok:
                (log.error if result.fatal else log.warning)("기동 점검 %s", line)
