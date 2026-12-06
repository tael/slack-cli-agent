"""The standard check set, in one place.

Two copies drift: a check added here would not reach the gate, and the gate
would call a profile bootable that the command rejects. Result formatting
lives here for the same reason: a failure must read the same whether a person
ran the command or a service refused to start.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import TextIO

from ..config.profile import Profile
from ..plugin.loader import PluginLoader
from .check import CheckResult, PreflightCheck, PreflightContext
from .checks import (
    ChannelSettingsReadableCheck,
    ChannelUserToolsCheck,
    CodexConfigLoadCheck,
    CompileCheck,
    CoreImportCheck,
    DuplicateMcpSystemCheck,
    EngineBinaryCheck,
    EngineHomeCredentialCheck,
    EngineSettingsCheck,
    FullDiskAccessCheck,
    McpCredentialCheck,
    McpOwnDirCheck,
    McpScriptOwnershipCheck,
    McpServerCheck,
    OwnerSettingsInertCheck,
    PluginAstCheck,
    ProfilePermissionCheck,
    ProfileUnknownKeysCheck,
    PromptFileCheck,
    PromptToolConsistencyCheck,
    ScriptCapabilityGradeCheck,
    SkillSymlinkCheck,
    SlackApiRegistrationCheck,
    SourceTreeCheck,
    ToolAllowlistEnforcementCheck,
    UsageCheckCommandCheck,
    WorkdirCheck,
)
from .runner import PreflightReport, PreflightRunner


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
            McpServerCheck(),
            McpOwnDirCheck(),
            # fatal 은 EngineSettingsCheck 가 결과마다 정한다 - 부재는 경고, 깨짐은 기동 정지.
            EngineSettingsCheck(),
            PromptFileCheck(required_names=list(required_prompts or ())),
            # fatal=False: only meant to prevent a misread config, not to block boot.
            ChannelSettingsReadableCheck(),
            OwnerSettingsInertCheck(),
            # fatal=False: a chmod fixes it, taking the bot down does not.
            ProfilePermissionCheck(),
            # fatal=False: 허용목록이 안 걸리는 엔진을 쓰는 것은 운영자의 선택일 수 있다.
            ToolAllowlistEnforcementCheck(),
            UsageCheckCommandCheck(),
            # fatal=False: 미설정과 오타가 같은 모습이 된다.
            ProfileUnknownKeysCheck(),
            ChannelUserToolsCheck(),
            # 표기가 안 풀리면 MCP 서버는 빈 자격으로 인증 실패만 낸다. 기동에서 막는다.
            McpCredentialCheck(),
            # 여기서 먼저 시도하지 않으면 깨진 코어가 기동 가능으로 통과하고
            # 죽어 launchd 재기동이 반복된다.
            CoreImportCheck(),
            # fatal=False: 원격 조회 실패도 경고로만 남긴다.
            SourceTreeCheck(),
            # 깨진 구문은 ast.parse 가 SyntaxError 로 터지고 PluginAstCheck 는 그것을
            # 건너뛰므로, 컴파일 점검이 PluginAstCheck 앞에 서야 기동 전에 걸린다.
            CompileCheck(),
            PluginAstCheck(),
            SkillSymlinkCheck(),
            CodexConfigLoadCheck(),
            McpScriptOwnershipCheck(),
            # fatal=False: 전체 디스크 접근은 권한 창 하나를 줄이는 사전 조치일 뿐이다.
            FullDiskAccessCheck(),
            # 아래 네 점검은 조직 지식이 없으면 아무것도 보지 않는다.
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
        for _, line in self.messages(report):
            print(line, file=stdout)
