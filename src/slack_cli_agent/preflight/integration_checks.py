"""Preflight checks that skills, MCP servers, engine homes and registries agree with each other."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import ClassVar

from ..config.profile import EXAMPLE_SUFFIX, EngineSpec, Profile
from ..config.settings import RuntimeSettings
from ..engine.environment import registry
from ..engine.registry import registry_for_profile
from ..slack.keychain_backend import backend_kind
from .check import CheckResult, PreflightCheck, PreflightContext
from .checks import _engine_specs


class SkillSymlinkCheck(PreflightCheck):
    """Checks that a skill symlink under `paths.skill_files` actually resolves.

    A skill granted through the engine's permission system but missing its
    directory leaves the tool with nowhere to read its instructions from —
    the skill silently has nothing in it. Only symlinks are inspected: a
    copied-in directory isn't the failure mode this guards against, and
    scanning it too would turn every ordinary install into a warning.
    """

    name: ClassVar[str] = "skill_symlinks"

    def run(self, ctx: PreflightContext) -> CheckResult:
        root = ctx.profile.paths.skill_files
        if not root.is_dir():
            return CheckResult(ok=True, detail="스킬 설치 자리가 없다")
        bad: list[str] = []
        seen_any = False
        for entry in sorted(root.iterdir()):
            if not entry.is_symlink():
                continue
            seen_any = True
            if not entry.exists():
                bad.append(f"{entry.name} : 심링크가 깨졌다 (대상 없음)")
                continue
            skill_md = entry / "SKILL.md"
            if not skill_md.exists():
                bad.append(f"{entry.name} : SKILL.md 가 없다 : {skill_md}")
        if bad:
            return CheckResult(ok=False, detail="; ".join(bad))
        if not seen_any:
            return CheckResult(ok=True, detail="점검할 스킬 심링크가 없다")
        return CheckResult(ok=True, detail="스킬 심링크 점검 통과")


class CodexConfigLoadCheck(PreflightCheck):
    """Checks that a configured per-bot engine home's config actually loads.

    For an engine that declares home_config_probe (codex: config.toml, read by
    `codex mcp list`). The file existing proves nothing about whether the CLI
    can parse it with the arguments this bot would actually pass — a bad MCP
    server block only shows up when something loads it. Left unchecked, the
    first real request is where that surfaces, as a silently missing tool
    rather than a boot failure.
    """

    name: ClassVar[str] = "codex_config_load"

    def __init__(self, timeout: float = 30.0) -> None:
        self._timeout = timeout

    def run(self, ctx: PreflightContext) -> CheckResult:
        engines = registry_for_profile(ctx.profile)
        targets: list[tuple[EngineSpec, Path, str, tuple[str, ...]]] = []
        for spec in _engine_specs(ctx.profile):
            engine_class = engines.engine_class(spec.type)
            probe = engine_class.home_config_probe if engine_class is not None else None
            policy = registry.policy_class(spec.type)
            home_var = policy.HOME_ENV_VAR if policy is not None else None
            if spec.home_dir is None or probe is None or not home_var:
                continue
            config_name, args = probe
            targets.append((spec, spec.home_dir / config_name, home_var, args))
        if not targets:
            return CheckResult(ok=True, detail="설정 로드를 점검할 봇별 엔진 홈이 없다")
        bad: list[str] = []
        for spec, config, home_var, args in targets:
            engine = spec.type
            if not config.exists():
                bad.append(f"{engine} 설정 없음 : {config}")
                continue
            if spec.binary.is_absolute():
                if not spec.binary.exists():
                    bad.append(f"{engine} 실행 파일이 없다 : {spec.binary}")
                    continue
                exe = str(spec.binary)
            else:
                found = shutil.which(str(spec.binary))
                if found is None:
                    bad.append(f"{engine} 실행 파일을 PATH 에서 못 찾는다 : {spec.binary}")
                    continue
                exe = found
            try:
                done = subprocess.run(
                    [exe, *args],
                    env={**os.environ, home_var: str(config.parent)},
                    capture_output=True,
                    text=True,
                    timeout=self._timeout,
                )
            except subprocess.TimeoutExpired:
                bad.append(f"{engine} 설정 읽기가 {self._timeout}초 안에 끝나지 않았다 : {config}")
                continue
            except OSError as exc:
                bad.append(f"{engine} 설정을 실행하지 못했다 : {exc}")
                continue
            if done.returncode != 0:
                tail = (done.stderr or done.stdout).strip().replace("\n", " ")[-300:]
                bad.append(f"{engine} 설정을 읽지 못한다 ({config}) : {tail}")
        if bad:
            return CheckResult(ok=False, detail="; ".join(bad))
        return CheckResult(ok=True, detail="엔진 홈 설정 로드 점검 통과")


class McpScriptOwnershipCheck(PreflightCheck):
    """Checks that a local MCP script doesn't hardcode another bot's state path.

    An MCP server runs as its own process, separate from this one, so it
    never receives the profile object a bot-side check reads from. Any path
    it needs is written straight into the script, and copying one bot's
    server to start another's carries that path along silently -- the clone
    posts to Slack, or returns data, under the original bot's identity.

    Comparison needs another profile to compare against, which only exists
    once this profile was itself loaded from a file -- a profile built in
    memory (`Profile.from_dict`, every test) has nothing on disk to find
    siblings next to, and the check correctly has nothing to say then.
    """

    name: ClassVar[str] = "mcp_script_ownership"

    def run(self, ctx: PreflightContext) -> CheckResult:
        scripts = [
            Path(spec.command)
            for spec in ctx.profile.mcp_servers.values()
            if not spec.is_remote and spec.command and Path(spec.command).suffix == ".py"
            and Path(spec.command).is_file()
        ]
        if not scripts:
            return CheckResult(ok=True, detail="점검할 로컬 MCP 스크립트가 없다")
        others = self._other_state_dir_names(ctx.profile)
        if not others:
            return CheckResult(ok=True, detail="비교할 다른 프로필이 없다")
        bad: list[str] = []
        for script in scripts:
            text = script.read_text(encoding="utf-8", errors="replace")
            for other_name, state_name in others:
                if state_name and state_name in text:
                    bad.append(
                        f"{script.name} 이 {other_name} 의 자리 {state_name} 를 참조한다. "
                        "그 봇의 자격으로 나간다"
                    )
        if bad:
            return CheckResult(ok=False, detail="; ".join(bad))
        return CheckResult(ok=True, detail="MCP 스크립트 명의 점검 통과")

    @staticmethod
    def _other_state_dir_names(profile: Profile) -> list[tuple[str, str]]:
        source = profile.source_file
        if source is None:
            return []
        pairs: list[tuple[str, str]] = []
        for path in sorted(source.parent.glob("*.json")):
            if path == source or path.name.endswith(EXAMPLE_SUFFIX):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, Mapping):
                continue
            other_name = str(data.get("name") or path.stem)
            if other_name == profile.name:
                continue
            state_dir = data.get("state_dir")
            state_name = Path(str(state_dir)).expanduser().name if state_dir else f".{other_name}"
            pairs.append((other_name, state_name))
        return pairs


class PromptToolConsistencyCheck(PreflightCheck):
    """Checks that a feature a prompt file promises has its tool in the
    common tool list -- the one every requester gets, not just the owner's.

    A prompt is read by every principal, so a feature it claims to perform
    ("I can search the web") has to work for every principal too. If the
    tool that feature needs only lives in an owner-only extra list, the
    first non-owner who asks gets a refusal the bot then has to explain,
    which risks explaining internal configuration to them. Which words
    promise which tools is
    org-specific persona writing, not something this package should guess
    at, so both the promise table and what counts as "the common tool list"
    are constructor arguments -- empty by default, meaning nothing is
    checked until the caller supplies them.
    """

    name: ClassVar[str] = "prompt_tool_consistency"

    def __init__(
        self,
        promises: Mapping[str, Sequence[str]] | None = None,
        base_tools: Sequence[str] = (),
    ) -> None:
        self._promises = {word: tuple(tools) for word, tools in (promises or {}).items()}
        self._base_tools = tuple(base_tools)

    def run(self, ctx: PreflightContext) -> CheckResult:
        if not self._promises:
            return CheckResult(ok=True, detail="점검할 프롬프트-도구 약속이 없다")
        prompts_dir = ctx.profile.paths.prompts
        if not prompts_dir.is_dir():
            return CheckResult(ok=True, detail="프롬프트 자리가 없다")
        bad: list[str] = []
        for path in sorted(prompts_dir.glob("*.md")):
            text = path.read_text(encoding="utf-8", errors="replace")
            for word, tools in self._promises.items():
                if word not in text:
                    continue
                for tool in tools:
                    if tool in self._base_tools:
                        continue
                    bad.append(
                        f"{path.name} : '{word}' 를 약속하는데 {tool} 이 공통 도구 목록에 없다"
                    )
        if bad:
            return CheckResult(ok=False, detail="; ".join(bad))
        return CheckResult(ok=True, detail="프롬프트 약속 대 도구 점검 통과")


class DuplicateMcpSystemCheck(PreflightCheck):
    """Checks that no more than one enabled MCP server points at the same
    backend system.

    When two servers answer for the same system, which one a request lands
    on is whichever the model happens to pick, and the two don't always
    return the same shape of answer -- a field present on one is silently
    missing from the other's response. Which
    server names refer to the same system is org knowledge this package has
    no way to infer from a bare name, so the grouping table is a
    constructor argument -- empty by default, meaning nothing is grouped
    until the caller supplies it.
    """

    name: ClassVar[str] = "duplicate_mcp_systems"

    def __init__(self, groups: Mapping[str, Sequence[str]] | None = None) -> None:
        self._groups = {system: tuple(patterns) for system, patterns in (groups or {}).items()}

    def run(self, ctx: PreflightContext) -> CheckResult:
        if not self._groups:
            return CheckResult(ok=True, detail="점검할 중복 시스템 그룹이 없다")
        enabled = [name for name, spec in ctx.profile.mcp_servers.items() if not spec.disabled]
        bad: list[str] = []
        for system, patterns in self._groups.items():
            hits = sorted({
                name for name in enabled
                for pattern in patterns
                if pattern.lower() in name.lower()
            })
            if len(hits) > 1:
                bad.append(f"{system} 조회 MCP 서버가 {hits} 로 둘 이상 열려 있다. 하나만 남긴다")
        if bad:
            return CheckResult(ok=False, detail="; ".join(bad))
        return CheckResult(ok=True, detail="MCP 서버 중복 점검 통과")


class FullDiskAccessCheck(PreflightCheck):
    """Warns, without blocking boot, when the engine's own process can't
    read past macOS's TCC-guarded folders, and tracks the binary path that
    was checked.

    A turn that touches a protected folder makes macOS pop a "python3.13
    wants to access another app's data" dialog, and that read then blocks
    until a person at the keyboard clicks it -- on a headless bot, nobody
    ever will. Granting Full Disk
    Access ahead of time avoids the dialog, but the grant is tied to one
    binary's exact path, and `uv`-managed interpreters move when `uv`
    re-provisions one, silently invalidating a grant that still looks fine
    in System Settings. This never blocks boot -- it has nothing to offer
    but the path and a warning.
    """

    name: ClassVar[str] = "full_disk_access"

    def __init__(
        self,
        *,
        binary: Path | None = None,
        tcc_db: Path | None = None,
        platform_name: str | None = None,
        now: str | None = None,
    ) -> None:
        self._binary = binary or Path(os.path.realpath(sys.executable))
        self._tcc_db = tcc_db or (Path.home() / "Library/Application Support/com.apple.TCC/TCC.db")
        self._platform = platform_name if platform_name is not None else sys.platform
        self._now = now

    def run(self, ctx: PreflightContext) -> CheckResult:
        if self._platform != "darwin":
            return CheckResult(ok=True, detail="macOS 가 아니라 해당 없음", fatal=False)
        fda: bool | None
        try:
            with open(self._tcc_db, "rb") as f:
                f.read(16)
            fda = True
        except PermissionError:
            fda = False
        except OSError:
            fda = None

        record_path = ctx.profile.state_dir / "fda_binary.json"
        try:
            prev = json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            prev = {}

        notes: list[str] = []
        if prev.get("path") and prev["path"] != str(self._binary):
            notes.append(
                f"봇 python 바이너리가 바뀌었다 : {prev['path']} → {self._binary}. "
                "전체 디스크 접근 권한을 새 경로에 다시 줘야 한다"
            )
        if fda is False:
            notes.append(f"전체 디스크 접근 권한 없음 : {self._binary}. 보호 폴더 접근 시 허용 창이 뜰 수 있다")

        try:
            record_path.parent.mkdir(parents=True, exist_ok=True)
            record_path.write_text(
                json.dumps(
                    {
                        "path": str(self._binary),
                        "fda": fda,
                        "checked": self._now or time.strftime("%Y-%m-%d %H:%M:%S"),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except OSError:
            pass

        if notes:
            return CheckResult(ok=False, detail="; ".join(notes), fatal=False)
        status = "있음" if fda else "없음" if fda is False else "판정 불가"
        return CheckResult(ok=True, detail=f"전체 디스크 접근 점검 : {self._binary} → {status}")


class ScriptCapabilityGradeCheck(PreflightCheck):
    """Checks that every top-level script in a directory carries a tier in
    a capabilities registry, and that the registry doesn't name a tier
    outside the allowed set or a script that isn't actually there.

    A shell tool with no declared tier is reachable by whatever default the
    permission system falls back to, which can be wide open rather than
    closed. The directory and registry file are constructor
    arguments; either being unset means there's nothing declared yet to
    check against, not a failure.
    """

    name: ClassVar[str] = "script_capability_grade"

    DEFAULT_VALID_TIERS: ClassVar[tuple[str, ...]] = ("all", "owner", "internal")

    def __init__(
        self,
        scripts_dir: Path | None = None,
        capabilities_file: Path | None = None,
        valid_tiers: Sequence[str] | None = None,
    ) -> None:
        self._scripts_dir = scripts_dir
        self._capabilities_file = capabilities_file
        self._valid_tiers = tuple(valid_tiers) if valid_tiers else self.DEFAULT_VALID_TIERS

    def run(self, ctx: PreflightContext) -> CheckResult:
        if self._scripts_dir is None or self._capabilities_file is None:
            return CheckResult(ok=True, detail="점검할 스크립트 등급 설정이 없다")
        if not self._capabilities_file.is_file():
            return CheckResult(ok=False, detail=f"등급 등록부가 없다 : {self._capabilities_file}")
        try:
            raw = json.loads(self._capabilities_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return CheckResult(ok=False, detail=f"등급 등록부를 읽지 못했다 : {exc}")
        caps = raw.get("capabilities", {}) if isinstance(raw, Mapping) else {}

        bad: list[str] = []
        if self._scripts_dir.is_dir():
            for path in sorted(self._scripts_dir.iterdir()):
                if path.suffix not in (".sh", ".py") or ".bak" in path.name:
                    continue
                if path.name.startswith("test_"):
                    continue
                if path.name not in caps:
                    bad.append(f"{path.name} 의 등급이 등록부에 없다")
        for script_name, cap in caps.items():
            if not isinstance(cap, Mapping):
                bad.append(f"{script_name} 의 등록 내용이 올바르지 않다")
                continue
            tier = cap.get("tier")
            if tier not in self._valid_tiers:
                bad.append(f"{script_name} 의 등급이 올바르지 않다 : {tier}")
            elif not cap.get("external") and not (self._scripts_dir / script_name).exists():
                bad.append(f"등록부에 있는 {script_name} 이 자리에 없다 : {self._scripts_dir / script_name}")
        if bad:
            return CheckResult(ok=False, detail="; ".join(bad))
        return CheckResult(ok=True, detail="스크립트 등급 점검 통과")


class SlackApiRegistrationCheck(PreflightCheck):
    """Checks that every raw `api_call("...")` name found in the given
    source files is registered, documented, and never one marked as
    banned.

    Calling the Slack Web API by a hand-typed method name skips whatever
    validation the higher-level client would have done -- it passes syntax
    and name-reference checks just as easily misspelled as correct, and a
    method that silently doesn't work in the context it's called from (a
    thread, say) only shows up once nobody is watching the error logs.
    Which files make these
    calls and where the registry lives are constructor arguments; with
    neither given there's nothing to scan yet, not a failure.
    """

    name: ClassVar[str] = "slack_api_registration"

    _CALL_RE = re.compile(r'api_call\(\s*"([A-Za-z0-9_.]+)"')

    def __init__(
        self,
        source_files: Sequence[Path] = (),
        registry_file: Path | None = None,
    ) -> None:
        self._source_files = tuple(source_files)
        self._registry_file = registry_file

    def run(self, ctx: PreflightContext) -> CheckResult:
        if not self._source_files and self._registry_file is None:
            return CheckResult(ok=True, detail="점검할 슬랙 API 등록부가 없다")
        if self._registry_file is None or not self._registry_file.is_file():
            return CheckResult(
                ok=False, detail=f"등록부가 없다 : {self._registry_file}"
            )
        try:
            registry_data = json.loads(self._registry_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return CheckResult(ok=False, detail=f"등록부를 읽지 못했다 : {exc}")
        banned = registry_data.get("_banned") or registry_data.get("_쓰지_않는다") or {}
        known = {
            method: item
            for method, item in registry_data.items()
            if not str(method).startswith("_")
        }

        called: set[str] = set()
        for path in self._source_files:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            called.update(self._CALL_RE.findall(text))

        bad: list[str] = []
        for method in sorted(called):
            if method in banned:
                reason = banned[method].get("이유", "") if isinstance(banned[method], Mapping) else ""
                bad.append(f"쓰지 않기로 한 API 를 부른다 : {method} ({reason})")
            elif method not in known:
                bad.append(f"등록부에 없는 API 를 부른다 : {method}")
        for method, item in known.items():
            if not isinstance(item, Mapping) or not item.get("doc") or not item.get("verified"):
                bad.append(f"문서 주소나 실측 날짜가 비었다 : {method}")

        if bad:
            return CheckResult(ok=False, detail="; ".join(bad))
        return CheckResult(ok=True, detail="슬랙 API 등록 점검 통과")


class KeychainBackendCheck(PreflightCheck):
    """Warns when secure_input is on but this host has no secret store.

    Without one, secure-input and secure-reveal refuse every request, so the
    feature is dead while the setting says it is on. fatal=False: the rest of
    the bot works without it.
    """

    name: ClassVar[str] = "keychain_backend"

    def __init__(self, *, backend: Callable[[], str | None] | None = None) -> None:
        self._backend = backend

    def run(self, ctx: PreflightContext) -> CheckResult:
        if not RuntimeSettings().override(ctx.profile.settings_override).secure_input:
            return CheckResult(ok=True, detail="secure_input 이 꺼져 있어 해당 없음")
        kind = (self._backend or backend_kind)()
        if kind is None:
            return CheckResult(
                ok=False,
                detail="secure_input 이 켜졌지만 키체인 백엔드가 없다. "
                "리눅스는 secret-tool(libsecret-tools) 또는 secretstorage 설치 필요",
                fatal=False,
            )
        return CheckResult(ok=True, detail=f"키체인 백엔드 : {kind}")
