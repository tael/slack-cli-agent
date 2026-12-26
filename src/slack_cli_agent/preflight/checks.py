"""Concrete preflight checks.

McpServerCheck also checks the shebang interpreter because a LaunchAgent's
narrow PATH (`/usr/bin:/bin:/usr/sbin:/sbin`) can make a `#!/usr/bin/env
node` shebang silently fail, dropping the tool without any error.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import ClassVar

from ..auth.policy import EFFORT_LEVELS, OWNER_EFFORT_MIN
from ..auth.principal import TrustLevel
from ..config.channel import EXTRA_READ_KEYS, ChannelConfig, ChannelRegistry
from ..config.channel import KNOWN_KEYS as CHANNEL_KNOWN_KEYS
from ..config.default_agents import default_agents
from ..config.profile import KNOWN_KEYS as PROFILE_KNOWN_KEYS
from ..config.profile import EngineSpec, Profile
from ..config.settings import RuntimeSettings
from ..core.errors import ConfigError
from ..engine.capability import ToolRestriction
from ..engine.claude_settings import load_merged_settings
from ..engine.environment import registry
from ..engine.mcp_health import (
    broken_mcp_servers,
    foreign_bot_mcp_paths,
    foreign_bot_skill_links,
    static_broken_mcp_servers,
)
from ..engine.registry import default_registry, registry_for_profile, research_engine_types
from ..prompt.library import PromptLibrary
from .check import CheckResult, PreflightCheck, PreflightContext

#: A login file readable past its owner is not isolated.
_SHARED_BITS = stat.S_IRWXG | stat.S_IRWXO


class PromptFileCheck(PreflightCheck):
    """Checks that the prompt files a turn will read exist and are not blank.

    Names are resolved the way PromptLibrary resolves them, so a name the
    package default serves passes. Every override in the state dir is checked
    too: the library reads it before the default, and a blank one fails the turn.
    """

    name: ClassVar[str] = "prompt_files"

    def __init__(self, required_names: list[str]) -> None:
        self._required_names = tuple(required_names)

    def run(self, ctx: PreflightContext) -> CheckResult:
        library = PromptLibrary(ctx.profile.paths.prompts)
        required = [_prompt_problem(raw, library.resolve(raw)) for raw in self._required_names]
        missing = [problem for problem in required if problem]
        if missing:
            return CheckResult(ok=False, detail="; ".join(missing))
        overrides_dir = ctx.profile.paths.prompts
        overrides = sorted(overrides_dir.glob("*.md")) if overrides_dir.is_dir() else []
        broken = [problem for path in overrides if path.is_file() and (problem := _prompt_problem(path.stem, path))]
        if broken:
            # fatal=False: an override the bot never reads would otherwise stop boot.
            return CheckResult(ok=False, detail="; ".join(broken), fatal=False)
        return CheckResult(ok=True, detail="프롬프트 파일 점검 통과")


class AgentFileCheck(PreflightCheck):
    """Reads the per-bot default worker files the way a turn does.

    A blank, unreadable or dangling <state>/agents file raises on every claude
    turn, so boot reports it first. fatal=False: only turns with subagents
    fail, and the prompts/ overrides warn the same way.
    """

    name: ClassVar[str] = "agent_files"

    def run(self, ctx: PreflightContext) -> CheckResult:
        profile = ctx.profile
        engines = registry_for_profile(profile)
        research = research_engine_types(engines)
        problems: list[str] = []
        specs = [profile.primary_engine]
        if profile.fallback_engine:
            specs.append(profile.fallback_engine)
        reads_files = False
        for spec in specs:
            engine_class = engines.engine_class(spec.type)
            takes = engine_class is not None and engine_class.takes_subagents
            reads_files = reads_files or (spec.takes_default_agents(takes) and not profile.agents_defaults_off)
            try:
                profile.agents_for(spec, engine_takes_subagents=takes, research_engine_types=research)
            except ConfigError as exc:
                if str(exc) not in problems:
                    problems.append(str(exc))
        if reads_files:
            try:
                unused = self._unread_files(profile)
            except (OSError, RuntimeError, ConfigError) as exc:
                problems.append(f"작업자 지시문 디렉터리를 읽지 못했다 : {profile.paths.agents} ({exc})")
            else:
                if unused:
                    problems.append(
                        f"어느 기본 작업자도 읽지 않는 파일 : {', '.join(unused)} ({profile.paths.agents})"
                    )
        if problems:
            return CheckResult(ok=False, fatal=False, detail="; ".join(problems))
        return CheckResult(ok=True, detail="작업자 지시문 파일 점검 통과")

    @staticmethod
    def _unread_files(profile: Profile) -> list[str]:
        """Files in agents/ that no turn reads: not a default worker, or one the profile replaces or switches off."""
        agents_dir = profile.paths.agents
        if not agents_dir.is_dir():
            return []
        read = set(default_agents()) - profile.agents_disabled - set(profile.agents)
        pointed = {d.prompt_file.resolve() for d in profile.agents.values() if d.prompt_file is not None}
        return sorted(
            path.name
            for path in agents_dir.glob("*.md")
            if path.stem not in read and path.resolve() not in pointed
        )


def _prompt_problem(name: str, path: Path) -> str:
    if not path.is_file():
        return f"{name} : 파일 없음 {path}"
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return f"{name} : 읽지 못했다 {path} ({exc.__class__.__name__})"
    if not text.strip():
        return f"{name} : 파일이 비어 있다 {path}"
    return ""


class WorkdirCheck(PreflightCheck):
    """Checks the work directory exists, is outside $HOME, and has no CLAUDE.md.

    A missing directory fails silently: subprocess can't set cwd, every
    request fails, but the bot boots fine with nothing logged. A directory
    under $HOME pulls global instructions into every turn's token budget.
    """

    name: ClassVar[str] = "workdir"

    def __init__(self, extra_dirs: list[str] | None = None) -> None:
        self._extra_dirs = tuple(extra_dirs or ())

    def run(self, ctx: PreflightContext) -> CheckResult:
        # Compared as paths, not strings: a string prefix reads
        # /Users/example-work as living inside /Users/example.
        home = Path.home().resolve()
        targets = [ctx.profile.work_root, *(ctx.profile.work_root / d for d in self._extra_dirs)]
        bad: list[str] = []
        for target in targets:
            if not target.is_dir():
                bad.append(f"작업 자리가 없다 : {target}")
            elif target.resolve().is_relative_to(home):
                bad.append(f"작업 자리가 홈 안에 있다 : {target}")
            elif (target / "CLAUDE.md").exists():
                bad.append(f"작업 자리에 CLAUDE.md 가 있다 : {target / 'CLAUDE.md'}")
        if bad:
            return CheckResult(ok=False, detail="; ".join(bad))
        return CheckResult(ok=True, detail="작업 자리 점검 통과")


class EngineBinaryCheck(PreflightCheck):
    """Checks that the primary/fallback engine binaries can be run now.

    An absolute path must be an executable file; a bare name is resolved via
    `shutil.which`.
    """

    name: ClassVar[str] = "engine_binary"

    def run(self, ctx: PreflightContext) -> CheckResult:
        bad: list[str] = []
        specs = [("1차", ctx.profile.primary_engine)]
        if ctx.profile.fallback_engine:
            specs.append(("2차", ctx.profile.fallback_engine))
        for label, spec in specs:
            problem = self._problem(spec.binary)
            if problem:
                bad.append(f"{label} {problem} : {spec.binary}")
        if bad:
            return CheckResult(ok=False, detail="; ".join(bad))
        return CheckResult(ok=True, detail="엔진 실행 파일 점검 통과")

    @staticmethod
    def _problem(binary: Path) -> str | None:
        if not binary.is_absolute():
            return None if shutil.which(str(binary)) else "엔진 실행 파일을 PATH 에서 못 찾는다"
        if not binary.exists():
            return "엔진 실행 파일이 없다"
        if binary.is_dir():
            return "엔진 실행 파일 경로가 디렉터리다"
        if not os.access(binary, os.X_OK):
            return "엔진 실행 파일에 실행 권한이 없다"
        return None


#: Slack user IDs start with U (person) or W (Enterprise Grid person).
_USER_ID_RE = re.compile(r"^[UW][A-Z0-9]{6,}$")


class ChannelUserToolsCheck(PreflightCheck):
    """Warns about a per-user tool table nobody would notice is broken.

    A mistyped key grants nothing and logs nothing — the person just never
    gets the tool. Tool names themselves aren't checked: what counts as a
    valid one differs per engine.
    """

    name: ClassVar[str] = "channel_user_tools"

    def run(self, ctx: PreflightContext) -> CheckResult:
        bad: list[str] = []
        for config in ChannelRegistry(ctx.profile.paths.channels).all().values():
            for user, tools in sorted(config.user_tools.items()):
                if not _USER_ID_RE.match(user):
                    bad.append(f"{config.name} user_tools 키가 사용자 ID 형식이 아니다 : {user}")
                elif not tools:
                    bad.append(f"{config.name} user_tools 의 도구 목록이 비어 있다 : {user}")
        if bad:
            return CheckResult(ok=False, detail="; ".join(bad), fatal=False)
        return CheckResult(ok=True, detail="채널 사용자별 도구 표 점검 통과")


class UsageCheckCommandCheck(PreflightCheck):
    """Checks the operator's usage check command can actually be run.

    A wrong path only shows up as an hourly warning in the log, which nobody
    reads. `fatal=False` — the bot answers fine without this check.
    """

    name: ClassVar[str] = "usage_check_command"

    def run(self, ctx: PreflightContext) -> CheckResult:
        command = ctx.profile.usage_check_command
        if not command:
            return CheckResult(ok=True, detail="사용량 확인 명령이 없다")
        binary = Path(command[0]).expanduser()
        if binary.is_absolute():
            if not binary.exists():
                return CheckResult(
                    ok=False, detail=f"사용량 확인 실행 파일이 없다 : {binary}", fatal=False
                )
            if not os.access(binary, os.X_OK):
                return CheckResult(
                    ok=False, detail=f"사용량 확인 실행 권한이 없다 : {binary}", fatal=False
                )
        elif shutil.which(str(binary)) is None:
            return CheckResult(
                ok=False,
                detail=f"사용량 확인 실행 파일을 PATH 에서 못 찾는다 : {binary}",
                fatal=False,
            )
        return CheckResult(ok=True, detail="사용량 확인 명령 점검 통과")


class ProfileUnknownKeysCheck(PreflightCheck):
    """Warns about profile keys the code never reads.

    `from_dict` takes the keys it knows and drops the rest, and
    `RuntimeSettings.override` ignores unknown `settings` keys the same way.
    A key that is one character off therefore boots fine with its feature
    off, which looks exactly like not configuring it at all. `fatal=False`:
    a typo is not a reason to keep the bot down.
    """

    name: ClassVar[str] = "profile_unknown_keys"

    def run(self, ctx: PreflightContext) -> CheckResult:
        source = ctx.profile.source_file
        if source is None:
            return CheckResult(ok=True, detail="파일에서 읽은 프로필이 아니다")
        try:
            data = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            # The profile in hand parsed once already, so this is a file that
            # changed or went away since. Boot is not the place to judge it.
            return CheckResult(ok=True, detail=f"프로필 원본을 다시 읽지 못했다 : {source}")
        if not isinstance(data, dict):
            return CheckResult(ok=True, detail="프로필 원본이 객체가 아니다")
        unknown = [key for key in sorted(data) if key not in PROFILE_KNOWN_KEYS]
        settings_block = data.get("settings")
        if isinstance(settings_block, dict):
            known_settings = set(RuntimeSettings.__dataclass_fields__)
            unknown += [
                f"settings.{key}" for key in sorted(settings_block) if key not in known_settings
            ]
        if unknown:
            return CheckResult(
                ok=False,
                detail="프로필에서 코드가 안 읽는 키가 있다 : " + ", ".join(unknown),
                fatal=False,
            )
        return CheckResult(ok=True, detail="프로필 키 점검 통과")


class ChannelUnknownKeysCheck(PreflightCheck):
    """Warns about channels.json keys that neither a field nor the core reads.

    Unknown keys survive in `ChannelConfig.extra` for plugins, so they are
    never dropped; a plugin's own key shows up here too. `fatal=False`.
    """

    name: ClassVar[str] = "channel_unknown_keys"

    def run(self, ctx: PreflightContext) -> CheckResult:
        path = ctx.profile.paths.channels
        if not path.exists():
            return CheckResult(ok=True, detail="채널 설정 파일이 없다")
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return CheckResult(ok=True, detail=f"채널 설정 원본을 다시 읽지 못했다 : {path}")
        if not isinstance(raw, dict):
            return CheckResult(ok=True, detail="채널 설정의 최상위가 객체가 아니다")
        known = CHANNEL_KNOWN_KEYS | EXTRA_READ_KEYS
        unknown = [
            f"{channel_id}.{key}"
            for channel_id, data in raw.items()
            if isinstance(data, Mapping)
            for key in sorted(data)
            if key not in known
        ]
        if unknown:
            return CheckResult(
                ok=False,
                detail="채널 설정에서 코어가 안 읽는 키가 있다 : " + ", ".join(unknown),
                fatal=False,
            )
        return CheckResult(ok=True, detail="채널 키 점검 통과")


class OwnerSettingsInertCheck(PreflightCheck):
    """Warns once at boot about channel settings that are silently ignored for the owner.

    `OWNER_EFFORT_MIN` always wins over a lower channel `effort` for the
    owner, so a value in channels.json can look active while never actually
    applying. `fatal=False` — this only prevents misreading the config, it
    doesn't block boot.

    A channel's `model` (and `advisor.executor`, which overrides it) is not checked:
    AccessPolicy.model_for applies it to the owner too, so warning about it
    would say the opposite of what happens.

    Engine-agnostic on purpose: AccessPolicy raises the owner's effort whatever
    the engine is, so an engine exception here would only hide the same dead
    setting for that bot.
    """

    name: ClassVar[str] = "owner_settings_inert"

    def run(self, ctx: PreflightContext) -> CheckResult:
        registry = ChannelRegistry(ctx.profile.paths.channels)
        dead: list[str] = []
        for config in registry.all().values():
            if config.effort in EFFORT_LEVELS and (
                EFFORT_LEVELS.index(config.effort) < EFFORT_LEVELS.index(OWNER_EFFORT_MIN)
            ):
                dead.append(f"{config.name} effort={config.effort}")
        if dead:
            return CheckResult(ok=False, detail="; ".join(dead), fatal=False)
        return CheckResult(ok=True, detail="소유자에게 적용되는 채널 설정 점검 통과")



class ChannelSettingsReadableCheck(PreflightCheck):
    """Warns at boot about channel values the read path could not read.

    The read path parses every channel on every request, so it falls back to
    the safe side for a bad value rather than stopping unrelated channels.
    That leaves only a log line, which nobody opens. This is the one place
    the operator is told the file says something the code ignores.

    fatal=False -- the affected channel already runs on the strict fallback.
    """

    name: ClassVar[str] = "channel_settings_readable"

    def run(self, ctx: PreflightContext) -> CheckResult:
        path = ctx.profile.paths.channels
        if not path.exists():
            return CheckResult(ok=True, detail="채널 설정 파일이 없다")
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            # Reading the file itself is another check's job.
            return CheckResult(ok=True, detail=f"채널 설정 원본을 다시 읽지 못했다 : {path}")
        if not isinstance(raw, dict):
            return CheckResult(ok=True, detail="채널 설정의 최상위가 객체가 아니다")
        rejected: list[str] = []
        for channel_id, data in raw.items():
            if not isinstance(data, Mapping):
                continue
            rejected.extend(ChannelConfig.lenient_from_dict(str(channel_id), data)[1])
        if rejected:
            return CheckResult(ok=False, detail="; ".join(rejected), fatal=False)
        return CheckResult(ok=True, detail="채널 설정 값 점검 통과")


class ToolAllowlistEnforcementCheck(PreflightCheck):
    """Warns when the configured engine cannot enforce a tool allowlist.

    The caller builds the same allowed_tools list for every engine, but only
    claude passes it to the CLI as an allowlist. Codex takes a sandbox mode --
    a different axis, not a weaker allowlist -- and agy enforces nothing. The
    fact belongs at configuration time: recording it per request would repeat
    the same sentence on every request that bot ever serves.

    A claude profile with an MCP server attached is reported too: the
    allowlist drops to server granularity for every request on it, and
    calling that "enforced" states more than the bot can hold.

    fatal=False -- running without an allowlist is a choice an operator may
    have made knowingly, and blocking boot would take the bot down for it.
    An engine this package does not ship (a plugin's) is not judged: reading
    "not registered here" as "enforces nothing" would be a false warning.
    """

    name: ClassVar[str] = "tool_allowlist_enforcement"

    def run(self, ctx: PreflightContext) -> CheckResult:
        engines = default_registry()
        weak: list[str] = []
        specs = [("1차", ctx.profile.primary_engine)]
        if ctx.profile.fallback_engine:
            specs.append(("2차", ctx.profile.fallback_engine))
        for label, spec in specs:
            engine_class = engines.engine_class(spec.type)
            if engine_class is None:
                continue
            actual = engine_class.configured_capabilities(
                spec, ctx.profile.mcp_servers
            ).tool_restriction
            if actual is ToolRestriction.EXACT_ALLOWLIST:
                continue
            if actual is ToolRestriction.SERVER_SCOPED_ALLOWLIST:
                # Named apart from the weaker engines: the allowlist does hold
                # for the built-in tools here, and what an operator would act on
                # is the MCP server, not the engine choice.
                weak.append(
                    f"{label} {spec.type} : MCP 서버가 붙어 있어 도구 제한이 {actual} 로"
                    " 내려간다 — 허용목록이 이름한 도구를 가진 서버는 통째로 열린다"
                )
                continue
            weak.append(f"{label} {spec.type} : 도구 제한이 {actual} 라 허용목록이 그대로 적용되지 않는다")
        if weak:
            return CheckResult(ok=False, detail="; ".join(weak), fatal=False)
        return CheckResult(ok=True, detail="도구 허용목록 강제 점검 통과")


class McpCredentialCheck(PreflightCheck):
    """Checks that every ${env:...}/${file:...} in an MCP server resolves now.

    Resolution happens when the engine command is built, so an unresolved
    reference would surface as one failed request at a time rather than as
    a configuration problem.
    """

    name: ClassVar[str] = "mcp_credentials"

    def run(self, ctx: PreflightContext) -> CheckResult:
        bad: list[str] = []
        for server in ctx.profile.mcp_servers.values():
            for resolve in (server.resolved_env, server.resolved_headers):
                try:
                    resolve()
                except ConfigError as exc:
                    bad.append(str(exc))
        if bad:
            return CheckResult(ok=False, detail="; ".join(bad))
        return CheckResult(ok=True, detail="MCP 자격 표기 점검 통과")


class ProfilePermissionCheck(PreflightCheck):
    """Warns when a profile carrying MCP credentials is readable past its owner.

    Tokens are rejected at load time, so a plain profile has nothing to
    hide -- warning on those would put a permanent warning on every bot
    whose profile lives in a repository. An MCP server's `env`/`headers`
    is the case the load check cannot see into, and only that one is
    judged here. `fatal=False`: a chmod fixes it, taking the bot down does not.
    """

    name: ClassVar[str] = "profile_permissions"

    def run(self, ctx: PreflightContext) -> CheckResult:
        path = ctx.profile.source_file
        if path is None or not path.is_file():
            return CheckResult(ok=True, detail="읽어 온 프로필 파일이 없다")
        # Inherited servers live in the operator's config, not in this file.
        declared = [spec for spec in ctx.profile.mcp_servers.values() if not spec.owner_only]
        if not any(spec.env or spec.headers for spec in declared):
            return CheckResult(ok=True, detail="프로필에 가릴 값이 없다")
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & _SHARED_BITS:
            return CheckResult(
                ok=False,
                detail=f"프로필을 소유자 밖에서도 읽을 수 있다 : {path} ({mode:o}) - chmod 600 으로 바꾼다",
                fatal=False,
            )
        return CheckResult(ok=True, detail="프로필 파일 권한 점검 통과")


class McpServerCheck(PreflightCheck):
    """Checks that MCP servers can boot right now.

    After sleep/wake, paths and binaries aren't guaranteed to still be
    valid, so this catches a tool going silently missing before it can
    answer with one quietly gone.

    `static_only` also looks for a missing `python -m` module and an
    unresolved env placeholder; it reads files and the environment, so a
    read-only run can use it. The default keeps the original checks.
    """

    name: ClassVar[str] = "mcp_server"

    def __init__(self, *, static_only: bool = False) -> None:
        self._static_only = static_only

    def run(self, ctx: PreflightContext) -> CheckResult:
        if not ctx.profile.mcp_servers:
            return CheckResult(ok=True, detail="선언된 MCP 서버 없음", fatal=False)
        find = static_broken_mcp_servers if self._static_only else broken_mcp_servers
        broken = find(ctx.profile.mcp_servers)
        if broken:
            return CheckResult(ok=False, detail="; ".join(broken))
        return CheckResult(ok=True, detail="MCP 기동 점검 통과")


class McpOwnDirCheck(PreflightCheck):
    """Checks MCP servers don't run out of another bot's state directory.

    Non-fatal so a peer still on an old layout keeps booting; the warning
    names the server and path to move into this bot's state_dir.
    """

    name: ClassVar[str] = "mcp_own_dir"

    def run(self, ctx: PreflightContext) -> CheckResult:
        found = foreign_bot_mcp_paths(ctx.profile.mcp_servers, ctx.profile.state_dir)
        found += foreign_bot_skill_links(ctx.profile.state_dir)
        if found:
            return CheckResult(ok=False, detail="; ".join(found), fatal=False)
        return CheckResult(ok=True, detail="MCP 서버와 스킬이 다른 봇 디렉터리에 기대지 않음")


class EngineSettingsCheck(PreflightCheck):
    """Checks the bot's own engine settings load before a request needs them.

    An engine that declares reads_settings_documents (claude, through
    --settings) gets them assembled per request. A broken file therefore
    passes boot and fails every request after it, and the requester only sees
    a failure reaction.

    Absent is a warning, not fatal: a freshly installed bot has no
    operational files yet. Present but unreadable is fatal -- the operator
    wrote a deny list and it is not reaching the engine.
    """

    name: ClassVar[str] = "engine_settings"

    def run(self, ctx: PreflightContext) -> CheckResult:
        names = self._engines_reading_settings(ctx.profile)
        if not names:
            return CheckResult(ok=True, detail="봇 전용 settings 를 읽는 엔진이 없는 프로필")
        paths = ctx.profile.paths
        missing: list[str] = []
        for engine in names:
            common = paths.engine_settings(engine)
            try:
                # Merged rather than per file: the deny baseline lives on the
                # document a turn runs under, so reading the files one by one
                # would leave it to be taken at that level's first request
                # instead of here.
                for level in TrustLevel:
                    load_merged_settings(
                        common, paths.engine_settings(f"{engine}.{level.name.lower()}"),
                    )
            except ConfigError as e:
                return CheckResult(ok=False, detail=str(e))
            if not common.exists():
                missing.append(str(common))
        if missing:
            return CheckResult(
                ok=False,
                detail=f"봇 전용 settings 가 없습니다 : {', '.join(missing)}",
                fatal=False,
            )
        return CheckResult(ok=True, detail="봇 전용 settings 점검 통과")

    @staticmethod
    def _engines_reading_settings(profile: Profile) -> list[str]:
        engines = registry_for_profile(profile)
        names: list[str] = []
        for spec in _engine_specs(profile):
            engine_class = engines.engine_class(spec.type)
            reads = engine_class is not None and engine_class.reads_settings_documents
            if reads and spec.type not in names:
                names.append(spec.type)
        return names


def _engine_specs(profile: Profile) -> list[EngineSpec]:
    specs = [profile.primary_engine]
    if profile.fallback_engine:
        specs.append(profile.fallback_engine)
    return specs


class EngineHomeCredentialCheck(PreflightCheck):
    """Checks that a per-bot engine home actually holds that engine's login.

    Splitting CODEX_HOME/HOME per bot works, but a fresh directory has no
    login in it and the engine then fails only when a request arrives —
    the bot looks alive and answers nothing. Which files an engine needs
    is declared on its environment policy.
    """

    name: ClassVar[str] = "engine_home_credentials"

    def run(self, ctx: PreflightContext) -> CheckResult:
        bad: list[str] = []
        specs = [("1차", ctx.profile.primary_engine)]
        if ctx.profile.fallback_engine:
            specs.append(("2차", ctx.profile.fallback_engine))
        for label, spec in specs:
            if spec.home_dir is None:
                continue
            policy = registry.policy_class(spec.type)
            if policy is None:
                # Engine registration is EngineBinaryCheck's concern; an
                # unknown engine must not turn into a credential failure.
                continue
            try:
                # Built, not just read: an engine that has no per-bot home
                # concept rejects home_dir here, and reading CREDENTIAL_FILES
                # alone would call that profile bootable.
                policy(profile_name=ctx.profile.name, home_dir=spec.home_dir)
            except ConfigError as exc:
                bad.append(f"{label} 엔진 : {exc}")
                continue
            bad.extend(self._missing(label, spec.home_dir, policy.CREDENTIAL_FILES))
            bad.extend(
                self._missing(
                    label, spec.home_dir, policy.OPTIONAL_CREDENTIAL_FILES, required=False
                )
            )
        if bad:
            return CheckResult(ok=False, detail="; ".join(bad))
        return CheckResult(ok=True, detail="엔진 홈 자격 점검 통과")

    @staticmethod
    def _missing(
        label: str,
        home_dir: Path,
        credentials: tuple[tuple[str, str], ...],
        *,
        required: bool = True,
    ) -> list[str]:
        bad: list[str] = []
        for relative, source in credentials:
            path = home_dir / relative
            if not path.is_file():
                # An optional credential lives in the keychain too, so its
                # absence says nothing about whether the engine can log in.
                if required:
                    bad.append(
                        f"{label} 엔진 홈에 자격 파일이 없다 : {path} (~/{source} 를 복사한다)"
                    )
                continue
            mode = path.stat().st_mode
            if mode & _SHARED_BITS:
                bad.append(f"{label} 엔진 자격 파일의 권한을 600 으로 바꿔라 : {path}")
            elif not mode & stat.S_IRUSR:
                # Nobody-can-read is as broken as everybody-can-read: the
                # engine fails at request time either way.
                bad.append(f"{label} 엔진 자격 파일을 소유자가 읽을 수 없다 : {path}")
        return bad
