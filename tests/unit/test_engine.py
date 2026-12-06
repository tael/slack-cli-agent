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
    def test_고유_키_맵으로_전체_필드가_있으면_판정_불가가_없다(self) -> None:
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

    def test_사전이_아니면_숫자는_전부_0이다(self) -> None:
        key_map = {"input_tokens": "in"}
        assert equivalent_values(Usage.from_native(None, key_map), Usage())
        assert equivalent_values(
            Usage.from_native("문자열", key_map),  # type: ignore[arg-type]
            Usage(),
        )

    def test_누락된_키는_0으로_채운다(self) -> None:
        key_map = {"input_tokens": "input_tokens"}
        usage = Usage.from_native({"input_tokens": 5}, key_map)
        assert usage.output_tokens == 0

    def test_사전이_아니면_네_항목_모두_판정_불가로_표시한다(self) -> None:
        """A value that could not be read must stay distinct from a value that was zero."""
        expected = frozenset(
            {"input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens"}
        )
        assert Usage.from_native(None, {"input_tokens": "in"}).unavailable == expected
        assert Usage.from_native(
            "문자열",  # type: ignore[arg-type]
            {"input_tokens": "in"},
        ).unavailable == expected

    def test_unavailable이_다르면_동등비교가_실패한다(self) -> None:
        """unavailable must join equality, or no test can see the difference."""
        a = Usage(input_tokens=1)
        b = Usage(input_tokens=1, unavailable=frozenset({"output_tokens"}))
        assert a != b

    def test_unavailable이_같으면_동등하다(self) -> None:
        a = Usage(input_tokens=1, unavailable=frozenset({"output_tokens"}))
        b = Usage(input_tokens=1, unavailable=frozenset({"output_tokens"}))
        assert a == b

    def test_equivalent_values는_unavailable을_무시하고_숫자만_비교한다(self) -> None:
        a = Usage(input_tokens=1, unavailable=frozenset({"output_tokens"}))
        b = Usage(input_tokens=1)
        assert a != b
        assert equivalent_values(a, b)

    @pytest.mark.parametrize(
        "field_name", ["input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens"],
    )
    def test_equivalent_values는_숫자가_다르면_False다(self, field_name: str) -> None:
        """Comparing only some fields would hide a mapping error in the skipped one."""
        값: dict[str, Any] = {field_name: 1}
        assert not equivalent_values(Usage(**값), Usage())

    def test_고유_키_맵으로_공통_어휘로_번역한다(self) -> None:
        key_map = {
            "input_tokens": "in", "output_tokens": "out",
            "cache_read_tokens": "cached", "cache_creation_tokens": "written",
        }
        usage = Usage.from_native({"in": 3, "out": 4, "cached": 5, "written": 6}, key_map)
        assert usage == Usage(input_tokens=3, output_tokens=4, cache_creation_tokens=6, cache_read_tokens=5)
        assert usage.unavailable == frozenset()

    def test_키_맵에_없는_공통_필드는_판정_불가다(self) -> None:
        """Some agents report no matching metric at all (e.g. agy has no cache_creation)."""
        key_map = {"input_tokens": "in", "output_tokens": "out"}
        usage = Usage.from_native({"in": 3, "out": 4}, key_map)
        assert usage.cache_creation_tokens == 0
        assert usage.cache_read_tokens == 0
        assert usage.unavailable == frozenset({"cache_creation_tokens", "cache_read_tokens"})

    def test_키_맵에_있어도_실제_데이터에_없으면_판정_불가다(self) -> None:
        key_map = {"input_tokens": "in", "cache_read_tokens": "cached"}
        usage = Usage.from_native({"in": 3}, key_map)
        assert usage.unavailable == frozenset({"output_tokens", "cache_creation_tokens", "cache_read_tokens"})

    def test_from_native에_사전이_아닌_값을_주면_전부_판정_불가다(self) -> None:
        usage = Usage.from_native(None, {"input_tokens": "in"})
        assert equivalent_values(usage, Usage())
        assert usage.unavailable == frozenset(
            {"input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens"}
        )


class TestEngineRequestResponse:
    def test_요청은_불변이다(self) -> None:
        req = request()
        with pytest.raises(dataclasses.FrozenInstanceError):
            req.prompt = "다른 말"  # type: ignore[misc]

    def test_응답은_불변이고_기본값을_가진다(self) -> None:
        resp = EngineResponse(
            ok=True, body="답", session_id="s", model_actual="m",
            elapsed=1.0, turns=1, usage=None,
        )
        assert resp.raw == {}
        assert resp.failure_reason is None
        assert resp.elapsed_source == ElapsedSource.UNKNOWN




class TestEngineABC:
    def test_직접_인스턴스화할_수_없다(self) -> None:
        with pytest.raises(TypeError):
            Engine(profile=None, settings=SETTINGS)  # type: ignore[abstract, arg-type]

    def test_기본_메서드는_빈_값을_돌려준다(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        assert engine.session_id_from(EngineResponse(
            ok=True, body="", session_id=None, model_actual=None,
            elapsed=0, turns=None, usage=None,
        )) is None
        assert engine.readable_paths_note((Path("/x"),)) == ""

    def test_턴별_지시_훅은_기반_클래스에_없다(self) -> None:
        """Resume turns resend directives through system_prompt; a hook would carry the same value twice."""
        assert not hasattr(Engine, "directives_for_turn")
        assert not hasattr(FallbackEngine, "directives_for_turn")


class TestEffortNormalization:
    """Callers speak one EFFORT_LEVELS vocabulary; each engine accepts a different range.

    Normalizing in one place keeps a profile value from meaning different things per engine.
    """

    def test_받는_값은_그대로_간다(self) -> None:
        assert normalize_effort("high", ("low", "medium", "high")) == "high"

    def test_빈_값은_기본값이다(self) -> None:
        assert normalize_effort("", EFFORT_LEVELS) == DEFAULT_EFFORT

    def test_사다리에_없는_값은_기본값이다(self) -> None:
        assert normalize_effort("고유-effort-값", EFFORT_LEVELS) == DEFAULT_EFFORT

    def test_못_받는_상위_값은_받는_것_중_가장_높은_것이_된다(self) -> None:
        """Falling back to the default would run shallower than the channel asked."""
        assert normalize_effort("max", ("low", "medium", "high")) == "high"
        assert normalize_effort("xhigh", ("low", "medium", "high")) == "high"

    def test_못_받는_하위_값은_받는_것_중_가장_낮은_것이_된다(self) -> None:
        assert normalize_effort("low", ("high", "max")) == "high"

    def test_기본값을_안_받는_엔진도_사다리를_따른다(self) -> None:
        assert normalize_effort("", ("low", "high")) == "low"


class TestEngineRegistry:
    def test_등록한_엔진을_이름으로_만든다(self, tmp_path: Path) -> None:
        registry = EngineRegistry()
        registry.register(ClaudeEngine)
        profile = claude_profile(tmp_path)
        engine = registry.create("claude", profile, SETTINGS)
        assert isinstance(engine, ClaudeEngine)

    def test_등록되지_않은_이름은_설정_오류다(self, tmp_path: Path) -> None:
        registry = EngineRegistry()
        profile = claude_profile(tmp_path)
        with pytest.raises(ConfigError):
            registry.create("codex", profile, SETTINGS)

    def test_이용_가능한_이름_목록(self) -> None:
        registry = EngineRegistry()
        registry.register(ClaudeEngine)
        registry.register(CodexEngine)
        assert registry.available() == ["claude", "codex"]




class TestClaudeEngineBuildCommand:
    def test_새_세션은_session_id_옵션을_쓴다(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        cmd = engine.build_command(request(resume=False))
        assert cmd[0] == "claude"
        assert "--session-id" in cmd
        assert "--resume" not in cmd
        idx = cmd.index("--session-id")
        assert cmd[idx + 1] == "11111111-1111-1111-1111-111111111111"

    def test_재개_세션은_resume_옵션을_쓴다(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        cmd = engine.build_command(request(resume=True))
        assert "--resume" in cmd
        assert "--session-id" not in cmd

    def test_읽기_경로마다_add_dir을_붙인다(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        cmd = engine.build_command(request())
        add_dir_positions = [i for i, tok in enumerate(cmd) if tok == "--add-dir"]
        assert len(add_dir_positions) == 2
        assert cmd[add_dir_positions[0] + 1] == "/tmp/a"
        assert cmd[add_dir_positions[1] + 1] == "/tmp/b"

    def test_프롬프트는_이중_대시_뒤에_마지막으로_온다(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        cmd = engine.build_command(request(prompt="-rf 로 시작하는 말"))
        assert cmd[-2:] == ["--", "-rf 로 시작하는 말"]

    def test_허용_도구_목록을_쉼표로_잇는다(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        cmd = engine.build_command(request(tools=ToolSelection.allow(["Read", "Grep", "Glob"])))
        idx = cmd.index("--allowedTools")
        assert cmd[idx + 1] == "Read,Grep,Glob"

    def test_모델과_effort를_전달한다(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        cmd = engine.build_command(request(model="claude-opus-5", effort="high"))
        assert cmd[cmd.index("--model") + 1] == "claude-opus-5"
        assert cmd[cmd.index("--effort") + 1] == "high"

    def test_effort가_비면_기본값을_싣는다(self, tmp_path: Path) -> None:
        """An empty value would reach the CLI as --effort with no argument."""
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(request(effort=""))
        assert cmd[cmd.index("--effort") + 1] == DEFAULT_EFFORT

    def test_사다리에_없는_effort는_기본값이_된다(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(request(effort="아무값"))
        assert cmd[cmd.index("--effort") + 1] == DEFAULT_EFFORT

    def test_claude는_사다리_전체를_받는다(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        assert ClaudeEngine.supported_efforts == EFFORT_LEVELS
        cmd = engine.build_command(request(effort="max"))
        assert cmd[cmd.index("--effort") + 1] == "max"

    def test_사용자_settings_를_배제한다(self, tmp_path: Path) -> None:
        """Otherwise the user ~/.claude/settings.json permissions.allow and hooks ride along on bot turns.

        project is excluded too: a channel workdir may be any repo whose .claude/settings.json
        injects env and hooks into the turn.
        """
        cmd = ClaudeEngine(claude_profile(tmp_path), SETTINGS).build_command(request())
        assert cmd[cmd.index("--setting-sources") + 1] == ""

    def test_기본_파일도_진행_로그도_없어도_가드_훅은_실린다(self, tmp_path: Path) -> None:
        """The guard dispatcher and the Stop review hook are engine defaults, so they ride on --settings
        every turn even with no settings file and no progress log.

        Permission deny does not belong here: guards are hooks, not permissions.
        """
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        cmd = engine.build_command(request())
        실린것 = json.loads(cmd[cmd.index("--settings") + 1])
        pretool = 실린것["hooks"]["PreToolUse"]
        assert [g["matcher"] for g in pretool] == ["*"]
        assert "guard/pretool/dispatch.py" in pretool[0]["hooks"][0]["command"]
        assert 실린것["hooks"]["Stop"]
        assert not (실린것.get("permissions") or {}).get("deny")

    def test_PR과_커밋_귀속_문구를_끈다(self, tmp_path: Path) -> None:
        """With --setting-sources "" the user attribution setting is gone, so PR bodies gained a
        Generated with Claude Code line. The engine default must overwrite even a profile that turns it on.
        """
        profile = claude_profile(tmp_path)
        path = profile.paths.engine_settings("claude")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"attribution": {"pr": "켜기"}}), encoding="utf-8")
        cmd = ClaudeEngine(profile, SETTINGS).build_command(request())
        실린것 = json.loads(cmd[cmd.index("--settings") + 1])
        assert 실린것["attribution"] == {"commit": "", "pr": ""}

    @staticmethod
    def 기본_settings를_쓴다(profile, 내용: dict) -> None:
        path = profile.paths.engine_settings("claude")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(내용), encoding="utf-8")

    def test_기본_파일이_있으면_진행_로그가_없어도_붙인다(self, tmp_path: Path) -> None:
        """With user settings excluded, deny has nowhere else to come from."""
        profile = claude_profile(tmp_path)
        self.기본_settings를_쓴다(profile, {"permissions": {"deny": ["Bash"]}})
        cmd = ClaudeEngine(profile, SETTINGS).build_command(request())
        실린것 = json.loads(cmd[cmd.index("--settings") + 1])
        assert 실린것["permissions"]["deny"] == ["Bash"]

    def test_기본_파일과_진행_훅이_한_값으로_간다(self, tmp_path: Path) -> None:
        """--settings takes a single value; passing it twice makes the later one overwrite the earlier."""
        profile = claude_profile(tmp_path)
        self.기본_settings를_쓴다(profile, {"permissions": {"deny": ["Bash"]}})
        engine = ClaudeEngine(profile, SETTINGS)
        cmd = engine.build_command(request(progress_log=tmp_path / "p.log"))
        assert cmd.count("--settings") == 1
        실린것 = json.loads(cmd[cmd.index("--settings") + 1])
        assert 실린것["permissions"]["deny"] == ["Bash"]
        assert 실린것["hooks"]["PreToolUse"]

    def test_기본_파일의_훅도_함께_남는다(self, tmp_path: Path) -> None:
        """If the progress hook overwrote the operator hook, that hook would silently stop running."""
        profile = claude_profile(tmp_path)
        self.기본_settings를_쓴다(
            profile,
            {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"command": "운영자"}]}]}},
        )
        engine = ClaudeEngine(profile, SETTINGS)
        cmd = engine.build_command(request(progress_log=tmp_path / "p.log"))
        실린것 = json.loads(cmd[cmd.index("--settings") + 1])
        # operator hook + progress hook + guard dispatcher
        commands = [h["command"] for g in 실린것["hooks"]["PreToolUse"] for h in g["hooks"]]
        assert len(commands) == 3
        assert commands[0] == "운영자"
        assert any("guard/pretool/dispatch.py" in c for c in commands)

    @staticmethod
    def 덧씌움을_쓴다(profile, 수준: str, 내용: dict) -> None:
        path = profile.paths.engine_settings(f"claude.{수준}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(내용), encoding="utf-8")

    def test_신뢰_수준별_덧씌움이_실린다(self, tmp_path: Path) -> None:
        """Per-level overlays layer onto one common file; separate files per level would force
        keeping identical owner and trusted copies in sync.
        """
        from slack_cli_agent.auth.principal import TrustLevel

        profile = claude_profile(tmp_path)
        self.기본_settings를_쓴다(profile, {"permissions": {"deny": ["공통"]}})
        self.덧씌움을_쓴다(profile, "general", {"permissions": {"deny": ["일반만"]}})
        engine = ClaudeEngine(profile, SETTINGS)

        일반 = engine.build_command(request(trust_level=TrustLevel.GENERAL))
        deny = json.loads(일반[일반.index("--settings") + 1])["permissions"]["deny"]
        assert deny == ["공통", "일반만"]

        소유자 = engine.build_command(request(trust_level=TrustLevel.OWNER))
        assert json.loads(소유자[소유자.index("--settings") + 1])["permissions"]["deny"] == ["공통"]

    def test_덧씌움이_없으면_기본만_실린다(self, tmp_path: Path) -> None:
        """Per-level files are operational artifacts and may be absent."""
        from slack_cli_agent.auth.principal import TrustLevel

        profile = claude_profile(tmp_path)
        self.기본_settings를_쓴다(profile, {"permissions": {"deny": ["공통"]}})
        cmd = ClaudeEngine(profile, SETTINGS).build_command(
            request(trust_level=TrustLevel.GENERAL)
        )
        assert json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"] == ["공통"]

    def test_OWNER_요청은_소유자_덧씌움을_받는다(self, tmp_path: Path) -> None:
        """_settings_value reads only request.trust_level; the controller bot never arrives as OWNER."""
        profile = claude_profile(tmp_path)
        self.기본_settings를_쓴다(profile, {"permissions": {"deny": ["공통"]}})
        self.덧씌움을_쓴다(profile, "owner", {"permissions": {"deny": ["소유자전용"]}})
        engine = ClaudeEngine(profile, SETTINGS)

        cmd = engine.build_command(request(trust_level=TrustLevel.OWNER))
        assert json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"] == [
            "공통", "소유자전용",
        ]


class Test위임_원장_쓰기_차단:
    """The delegation ledger is JSON owned by the same OS user, so the by check only filters honest
    writers. A delegated turn writing a line there would make the next controller message count as
    delegated.
    """

    @staticmethod
    def _엔진(tmp_path: Path) -> Any:
        primary = {"type": "claude", "binary": "claude", "model": "claude-sonnet-5"}
        data: dict[str, Any] = {
            "name": "example", "primary_engine": primary, "owner_user_id": "U1",
            "troubleshoot_channel": "C1", "state_dir": str(tmp_path / "state"),
            "delegation_ledger": str(tmp_path / "delegations.json"),
            "delegation_by": "mametchi",
            "delegation_record": str(tmp_path / "record.json"),
        }
        profile = Profile.from_dict(data)
        TestClaudeEngineBuildCommand.기본_settings를_쓴다(profile, {"permissions": {"deny": ["공통"]}})
        return ClaudeEngine(profile, SETTINGS)

    def test_비소유자_턴은_원장_파일_쓰기를_거부받는다(self, tmp_path: Path) -> None:
        engine = self._엔진(tmp_path)
        cmd = engine.build_command(request(
            trust_level=TrustLevel.GENERAL, delegated=True,
            tools=ToolSelection.allow(["Read", "Bash", "Write", "Edit"]),
        ))
        deny = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"]
        원장 = (tmp_path / "delegations.json").resolve()
        assert f"Edit(/{원장})" in deny
        assert f"Write(/{원장})" in deny
        assert "공통" in deny

    def test_비소유자_턴은_이_봇이_쓰는_위임_기록_쓰기도_거부받는다(self, tmp_path: Path) -> None:
        """delegation_record is the ledger the paired bot reads; a non-owner turn writing there
        would forge a delegation to that bot.
        """
        engine = self._엔진(tmp_path)
        cmd = engine.build_command(request(
            trust_level=TrustLevel.GENERAL, delegated=True,
            tools=ToolSelection.allow(["Read", "Bash", "Write", "Edit"]),
        ))
        deny = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"]
        기록 = (tmp_path / "record.json").resolve()
        assert f"Edit(/{기록})" in deny
        assert f"Write(/{기록})" in deny

    def test_소유자_턴은_원장_차단을_받지_않는다(self, tmp_path: Path) -> None:
        engine = self._엔진(tmp_path)
        cmd = engine.build_command(request(trust_level=TrustLevel.OWNER))
        deny = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"]
        assert deny == ["공통"]


class Test오너전권_설정_덧씌움:
    """Really allowing Bash/Edit for a non-owner in an operator_full channel needs the --settings
    deny axis released too, not just the tool-name axis. Otherwise a tool is allowed by name while
    settings still denies it.
    """

    @staticmethod
    def _엔진(tmp_path: Path, 일반_덧씌움: dict, 운영자전권_덧씌움: dict | None = None) -> Any:
        profile = claude_profile(tmp_path)
        TestClaudeEngineBuildCommand.기본_settings를_쓴다(profile, {})
        TestClaudeEngineBuildCommand.덧씌움을_쓴다(profile, "general", 일반_덧씌움)
        if 운영자전권_덧씌움 is not None:
            TestClaudeEngineBuildCommand.덧씌움을_쓴다(profile, "operator_full", 운영자전권_덧씌움)
        return ClaudeEngine(profile, SETTINGS)

    def test_보통_GENERAL_요청은_general_덧씌움의_차단을_그대로_받는다(
        self, tmp_path: Path
    ) -> None:
        engine = self._엔진(
            tmp_path, {"permissions": {"deny": ["Bash", "Edit", "Write", "NotebookEdit"]}}
        )
        cmd = engine.build_command(
            request(trust_level=TrustLevel.GENERAL, tools=ToolSelection.allow(["Read"]))
        )
        deny = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"]
        assert "Bash" in deny

    def test_이름으로_Bash가_허용된_GENERAL_요청은_operator_full_덧씌움을_받아_안_막힌다(
        self, tmp_path: Path
    ) -> None:
        """Bash/Edit already in the allowlist means the policy layer granted operator_full,
        which is the only signal available here: the engine layer never sees the channel.
        """
        engine = self._엔진(
            tmp_path,
            {"permissions": {"deny": ["Bash", "Edit", "Write", "NotebookEdit"]}},
            운영자전권_덧씌움={"permissions": {"deny": []}},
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

    def test_공통_파일의_자격증명_차단은_operator_full_에서도_남는다(
        self, tmp_path: Path
    ) -> None:
        profile = claude_profile(tmp_path)
        TestClaudeEngineBuildCommand.기본_settings를_쓴다(
            profile, {"permissions": {"deny": ["공통자격증명"]}}
        )
        TestClaudeEngineBuildCommand.덧씌움을_쓴다(
            profile, "general", {"permissions": {"deny": ["Bash", "Edit"]}}
        )
        engine = ClaudeEngine(profile, SETTINGS)
        cmd = engine.build_command(
            request(trust_level=TrustLevel.GENERAL, tools=ToolSelection.allow(["Read", "Bash"]))
        )
        deny = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"]
        assert deny == ["공통자격증명"]

    def test_OWNER_요청은_도구_이름과_무관하게_general_로_안_바뀐다(
        self, tmp_path: Path
    ) -> None:
        """The allowlist signal is read only for GENERAL requests; an owner never takes this branch."""
        engine = self._엔진(
            tmp_path, {"permissions": {"deny": ["Bash", "Edit", "Write", "NotebookEdit"]}}
        )
        cmd = engine.build_command(
            request(trust_level=TrustLevel.OWNER, tools=ToolSelection.allow(["Read", "Bash"]))
        )
        assert "--settings" not in cmd or json.loads(
            cmd[cmd.index("--settings") + 1]
        ).get("permissions", {}).get("deny", []) == []

    def test_TRUSTED_요청은_신호와_무관하게_trusted_덧씌움을_그대로_받는다(
        self, tmp_path: Path
    ) -> None:
        """TRUSTED has no deny overlay to begin with, so it stays at its own level either way."""
        profile = claude_profile(tmp_path)
        TestClaudeEngineBuildCommand.기본_settings를_쓴다(profile, {})
        TestClaudeEngineBuildCommand.덧씌움을_쓴다(
            profile, "trusted", {"permissions": {"deny": ["신뢰전용"]}}
        )
        TestClaudeEngineBuildCommand.덧씌움을_쓴다(
            profile, "general", {"permissions": {"deny": ["Bash", "Edit"]}}
        )
        engine = ClaudeEngine(profile, SETTINGS)
        cmd = engine.build_command(
            request(trust_level=TrustLevel.TRUSTED, tools=ToolSelection.allow(["Read", "Bash"]))
        )
        deny = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"]
        assert deny == ["신뢰전용"]

    def test_기본_파일이_깨졌으면_ConfigError_다(self, tmp_path: Path) -> None:
        from slack_cli_agent.core.errors import ConfigError

        profile = claude_profile(tmp_path)
        path = profile.paths.engine_settings("claude")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("json 이 아니다", encoding="utf-8")
        with pytest.raises(ConfigError):
            ClaudeEngine(profile, SETTINGS).build_command(request())

    def test_진행_로그가_있으면_도구_시작_훅을_등록한다(self, tmp_path: Path) -> None:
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

    def test_공백이_든_경로도_한_인자로_전달된다(self, tmp_path: Path) -> None:
        import shlex

        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        log_path = tmp_path / "빈 칸 있는 경로" / "C1-1.0.log"
        cmd = engine.build_command(request(progress_log=log_path))
        loaded = json.loads(cmd[cmd.index("--settings") + 1])
        command = loaded["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        assert shlex.split(command)[-1] == str(log_path)


class TestClaudeEngineNewSessionId:
    def test_uuid_형식을_돌려준다(self, tmp_path: Path) -> None:
        import uuid

        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        sid = engine.new_session_id()
        assert uuid.UUID(sid)


class TestClaudeEngineParse:
    def test_정상_응답을_그대로_읽는다(self, tmp_path: Path) -> None:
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

    def test_결과가_비면_실패로_본다(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        resp = engine.parse(json.dumps({"result": "  ", "is_error": False}), "", 0)
        assert resp.ok is False
        assert resp.failure_reason == "empty_response"

    def test_usage_사전에_캐시_키가_없으면_판정_불가다(self, tmp_path: Path) -> None:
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

    def test_비정상_종료는_nonzero_exit이다(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        resp = engine.parse("이상한 출력", "에러", 1)
        assert resp.ok is False
        assert resp.failure_reason == "nonzero_exit"

    def test_거부는_model_refusal로_사유를_가른다(self, tmp_path: Path) -> None:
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

    def test_카테고리를_못_읽은_거부도_model_refusal이다(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        resp = engine.parse("API Error: safeguards flagged this message", "", 1)
        assert resp.failure_reason == "model_refusal"
        assert resp.failure_detail.code == "unknown"

    def test_거부는_새_세션_재시도_대상이_아니다(self) -> None:
        from slack_cli_agent.session.manager import NO_RETRY_REASONS

        assert "model_refusal" in NO_RETRY_REASONS

    def test_json이_아니면_bad_json이다(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        resp = engine.parse("{이건 json이 아니다", "", 0)
        assert resp.failure_reason == "bad_json"

    def test_429_상태코드는_비정상_종료여도_한도_소진이다(self, tmp_path: Path) -> None:
        """subtype stays success while api_error_status is 429, so the exit code alone cannot catch it."""
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        payload = {"subtype": "success", "api_error_status": 429, "result": "limit · resets 3am"}
        resp = engine.parse(json.dumps(payload), "", 1)
        assert resp.ok is False
        assert resp.failure_reason == "usage_limit"

    def test_한도_힌트_문구도_잡는다(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        payload = {"subtype": "success", "result": "You have hit your limit for this week"}
        resp = engine.parse(json.dumps(payload), "", 1)
        assert resp.failure_reason == "usage_limit"

    def test_is_error_subtype에_limit이_있으면_한도_소진이다(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        payload = {"is_error": True, "subtype": "error_max_limit", "result": ""}
        resp = engine.parse(json.dumps(payload), "", 0)
        assert resp.failure_reason == "usage_limit"

    def test_is_error_한도_안내는_사람에게_보이는_문구다(self, tmp_path: Path) -> None:
        """Limit detection and fallback happen on this path; with no notice a person sees only a
        failure mark and no reason.
        """
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        payload = {"is_error": True, "subtype": "error_max_limit", "result": ""}
        resp = engine.parse(json.dumps(payload), "", 0)
        assert resp.user_facing is True
        assert resp.body.strip()

    def test_일반_is_error는_안내를_게시하지_않는다(self, tmp_path: Path) -> None:
        """A non-limit failure body adds nothing to the failure mark."""
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        payload = {"is_error": True, "subtype": "error_during_execution"}
        resp = engine.parse(json.dumps(payload), "", 0)
        assert resp.user_facing is False

    def test_일반_is_error는_한도가_아니다(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        payload = {"is_error": True, "subtype": "error_during_execution"}
        resp = engine.parse(json.dumps(payload), "", 0)
        assert resp.ok is False
        assert resp.failure_reason == "is_error"

    def test_duration_ms를_초로_바꿔_elapsed에_담는다(self, tmp_path: Path) -> None:
        """The claude result event reports duration_ms, and the engine fills elapsed from it,
        so elapsed_source is 'engine' rather than the runner wall clock.
        """
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        payload = {"result": "답", "is_error": False, "duration_ms": 4369}
        resp = engine.parse(json.dumps(payload), "", 0)
        assert resp.elapsed == pytest.approx(4.369)
        assert resp.elapsed_source == "engine"

    def test_duration_ms가_없으면_elapsed는_판정_불가로_남는다(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        payload = {"result": "답", "is_error": False}
        resp = engine.parse(json.dumps(payload), "", 0)
        assert resp.elapsed == 0.0
        assert resp.elapsed_source == "unknown"


class TestClaudeEngineDetectUsageLimit:
    def test_한도_소진이_아니면_none이다(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = ClaudeEngine(profile, SETTINGS)
        resp = engine.parse(json.dumps({"result": "정상 답변"}), "", 0)
        assert engine.detect_usage_limit(resp) is None

    def test_한도_소진이면_detail을_담아_돌려준다(self, tmp_path: Path) -> None:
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


class Test도구축_선언은_명령에서_끌어온다:
    """If the declaration echoed the request value it would always match and audit nothing.

    Declare the axis only when the built command actually closed the tools.
    """

    def test_허용목록이면_닫는_인자가_실리고_축도_그렇게_선언한다(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        요청 = request(tools=ToolSelection.allow(["Read"]))
        assert "--tools" in engine.build_command(요청)
        assert engine.capabilities_for(요청).tool_restriction is ToolRestriction.EXACT_ALLOWLIST

    def test_닫는_인자가_빠지면_축이_내려간다(self, tmp_path: Path) -> None:
        class 닫지않는클로드(ClaudeEngine):
            def _tool_args(self, request: EngineRequest, mcp_servers: Mapping[str, Any]) -> list[str]:
                return ["--allowedTools", ",".join(request.tools.names)]

        engine = 닫지않는클로드(claude_profile(tmp_path), SETTINGS)
        요청 = request(tools=ToolSelection.allow(["Read"]))
        assert engine.capabilities_for(요청).tool_restriction is ToolRestriction.NONE

    def test_전면_금지도_같은_자리에서_본다(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        요청 = request(tools=ToolSelection.forbid_all())
        assert engine.capabilities_for(요청).tool_restriction is ToolRestriction.ALL_FORBIDDEN

    def test_제한이_없으면_그대로_none_이다(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        요청 = request(tools=ToolSelection.unrestricted())
        assert engine.capabilities_for(요청).tool_restriction is ToolRestriction.NONE


class TestCodexEngineBuildCommand:
    def test_새_스레드는_developer_instructions와_sandbox_workdir을_쓴다(self, tmp_path: Path) -> None:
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

    def test_읽기_전용_허용목록이면_프로필과_무관하게_read_only_로_내린다(self, tmp_path: Path) -> None:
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

    def test_읽기_전용_허용목록은_재개_턴에서도_내려간다(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(request(
            resume=True, model="gpt-5.6-sol", session_id="t-1",
            tools=ToolSelection.allow(["Read"]),
        ))
        assert 'sandbox_mode="read-only"' in cmd

    def test_쓰기_도구가_섞이면_프로필_값을_그대로_쓴다(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(request(
            resume=False, model="gpt-5.6-sol", trust_level=TrustLevel.OWNER,
            tools=ToolSelection.allow(["Read", "Write"]),
        ))
        assert 'sandbox_mode="danger-full-access"' in cmd

    @pytest.mark.parametrize("trust_level", [TrustLevel.OWNER])
    def test_workspace_write_프로필의_소유자와_controller_턴은_쓰기를_유지한다(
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
    def test_비소유자_읽기_턴은_스킬_허가가_붙어도_read_only_로_돈다(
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
        요청 = request(resume=False, trust_level=TrustLevel.GENERAL, tools=tools)
        cmd = engine.build_command(요청)

        assert 'sandbox_mode="read-only"' in cmd
        assert "sandbox_workspace_write.network_access=true" not in cmd
        assert "--approve-for-me" not in cmd
        assert engine.blocks_outbound_writes(요청)

    def test_비소유자_읽기_턴은_스킬_허가가_붙어도_MCP_쓰기_게이트를_닫는다(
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

    def test_도구_금지_턴은_read_only_로_돈다(self, tmp_path: Path) -> None:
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
        요청 = request(resume=False, trust_level=TrustLevel.GENERAL,
                     tools=ToolSelection.forbid_all())
        cmd = engine.build_command(요청)

        assert 'sandbox_mode="read-only"' in cmd
        assert "sandbox_workspace_write.network_access=true" not in cmd
        assert "--approve-for-me" not in cmd
        assert not any("WRITE_ENABLED" in tok for tok in cmd)
        assert engine.blocks_outbound_writes(요청)

    def _위임_codex(self, tmp_path: Path) -> CodexEngine:
        profile = profile_with(
            {"type": "claude", "binary": "claude", "model": "claude-sonnet-5"},
            fallback={"type": "codex", "binary": "codex", "model": "gpt-5.6-sol",
                      "options": {"sandbox": "workspace-write", "network": True}},
            tmp_path=tmp_path,
            mcp_servers={"jira": {"command": "jira-mcp",
                                  "turn_env": {"WRITE_ENABLED": "can_act"}}},
        )
        return CodexEngine(profile, SETTINGS)

    def test_위임_턴은_소유자처럼_샌드박스를_내리지_않는다(self, tmp_path: Path) -> None:
        """A delegated turn starts from an owner turn, so the fallback engine keeps the owner
        sandbox and gets no read-only note.
        """
        engine = self._위임_codex(tmp_path)
        for resume in (False, True):
            cmd = engine.build_command(request(
                resume=resume, trust_level=TrustLevel.GENERAL, delegated=True,
                tools=ToolSelection.allow(["Read", "Bash", "mcp__jira__create_issue"]),
            ))
            assert 'sandbox_mode="read-only"' not in cmd
            assert CodexEngine.DELEGATED_READONLY_NOTE not in cmd[-1]

    def test_위임이_아닌_비소유자_턴에는_위임_안내가_없다(self, tmp_path: Path) -> None:
        engine = self._위임_codex(tmp_path)
        cmd = engine.build_command(request(
            resume=False, trust_level=TrustLevel.GENERAL,
            tools=ToolSelection.allow(["Read", "Bash"]),
        ))
        assert CodexEngine.DELEGATED_READONLY_NOTE not in cmd[-1]

    def test_MCP_도구가_섞이면_내리지_않는다(self, tmp_path: Path) -> None:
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

    def test_요청_때문에_내려간_턴에도_바깥_쓰기_안내가_붙는다(self, tmp_path: Path) -> None:
        """The same note must go out when the request, not the profile, lowered the sandbox."""
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        요청 = request(resume=False, model="gpt-5.6-sol", tools=ToolSelection.allow(["Read"]))
        assert engine.blocks_outbound_writes(요청)
        assert "curl" in engine.write_paths_note(요청)

    def test_명령의_sandbox_와_선언한_격리가_같다(self, tmp_path: Path) -> None:
        """A declaration that differs from the command makes the audit record point elsewhere."""
        from slack_cli_agent.engine.capability import ExecutionIsolation

        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        요청 = request(resume=False, model="gpt-5.6-sol", tools=ToolSelection.allow(["Read"]))
        assert engine.capabilities_for(요청).execution_isolation is ExecutionIsolation.READONLY_SANDBOX
        assert 'sandbox_mode="read-only"' in engine.build_command(요청)

    def test_재개_스레드는_resume과_sandbox_mode를_쓴다(self, tmp_path: Path) -> None:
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

    def test_재개_스레드는_갱신된_지침을_프롬프트에_싣는다(self, tmp_path: Path) -> None:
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
        지침끝 = cmd[-1].index("이번턴만의지침")
        표식 = cmd[-1].index(UNTRUSTED_INPUT_MARK)
        assert 지침끝 < 표식 < cmd[-1].index("안녕")

    def test_지침이_비어도_슬랙_입력에_표식을_붙인다(self, tmp_path: Path) -> None:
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

    def test_소유자와_제어_봇의_요청은_지시로_표시한다(self, tmp_path: Path) -> None:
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

    def test_소유자가_아닌_요청은_자료_표식을_유지한다(self, tmp_path: Path) -> None:
        from slack_cli_agent.auth.principal import TrustLevel
        from slack_cli_agent.engine.base import OWNER_INPUT_MARK
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        req = replace(request(resume=True, model="gpt-5.6-sol", session_id="thread-abc",
                              system_prompt="지침"), trust_level=TrustLevel.TRUSTED)
        cmd = engine.build_command(req)
        assert UNTRUSTED_INPUT_MARK in cmd[-1]
        assert OWNER_INPUT_MARK not in cmd[-1]

    def test_재개_턴의_지침은_슬랙_입력과_같은_계층이다(self, tmp_path: Path) -> None:
        """Instructions carried inside one prompt string are not a native boundary; declaring NATIVE
        would make the contract check false.
        """
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        신규 = engine.capabilities_for(request(resume=False, model="gpt-5.6-sol"))
        재개 = engine.capabilities_for(request(resume=True, model="gpt-5.6-sol",
                                              session_id="thread-abc"))
        assert 신규.instruction_boundary is InstructionBoundary.NATIVE
        assert 재개.instruction_boundary is InstructionBoundary.PROMPT_ONLY

    def test_기본_sandbox는_제한하지_않는다(self, tmp_path: Path) -> None:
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

    def test_옵션의_sandbox값을_쓴다(self, tmp_path: Path) -> None:
        profile = codex_profile(tmp_path, options={"sandbox": "workspace-write"})
        engine = CodexEngine(profile, SETTINGS)
        cmd = engine.build_command(request(
            resume=False, model="gpt-5.6-sol", tools=ToolSelection.unrestricted(),
        ))
        assert 'sandbox_mode="workspace-write"' in cmd
        # workspace-write is the one mode that needs MCP tools to actually
        # run under codex's headless approval_policy=never.
        assert "--approve-for-me" in cmd

    def test_effort가_비어도_추론_강도를_명시한다(self, tmp_path: Path) -> None:
        """Omitting it runs at the CLI default, which disagrees with the effort in the audit record."""
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(request(model="gpt-5.6-sol", effort=""))
        assert f'model_reasoning_effort="{DEFAULT_EFFORT}"' in cmd

    def test_사다리에_없는_effort는_기본값이_된다(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(request(model="gpt-5.6-sol", effort="아무값"))
        assert f'model_reasoning_effort="{DEFAULT_EFFORT}"' in cmd


class TestCodexEngineDetectUsageLimit:
    def test_어떤_응답이어도_None이다(self, tmp_path: Path) -> None:
        """codex has no subscription limit, so reading one here would run fallback on a failure that
        is not a limit, even when the body quotes limit wording.
        """
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        정상 = EngineResponse(
            ok=True, body="답", session_id="th-1", model_actual=None,
            elapsed=0.0, turns=None, usage=None,
        )
        한도_문구 = EngineResponse(
            ok=False, body="usage limit reached", session_id=None, model_actual=None,
            elapsed=0.0, turns=None, usage=None, failure_reason="nonzero_exit",
        )
        assert engine.detect_usage_limit(정상) is None
        assert engine.detect_usage_limit(한도_문구) is None


class TestCodexEngineParse:
    def test_jsonl에서_본문과_thread_id를_읽는다(self, tmp_path: Path) -> None:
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

    def test_본문이_없으면_empty_response다(self, tmp_path: Path) -> None:
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        resp = engine.parse(json.dumps({"type": "thread.started", "thread_id": "th-2"}), "", 0)
        assert resp.ok is False
        assert resp.failure_reason == "empty_response"
        assert resp.session_id == "th-2"

    def test_비정상_종료는_nonzero_exit이다(self, tmp_path: Path) -> None:
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        resp = engine.parse("", "실패", 1)
        assert resp.failure_reason == "nonzero_exit"

    def test_jsonl이_아니면_bad_json이다(self, tmp_path: Path) -> None:
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        resp = engine.parse("이건 jsonl이 아니다", "", 0)
        assert resp.failure_reason == "bad_json"

    def test_codex_고유_캐시_키를_공통_어휘로_옮긴다(self, tmp_path: Path) -> None:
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

    def test_사용량_사전에_캐시_키가_없으면_판정_불가다(self, tmp_path: Path) -> None:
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

    def test_codex는_출력에_duration이_없어_elapsed가_늘_판정_불가다(self, tmp_path: Path) -> None:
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

    def test_도구_호출_이름을_raw에_모은다(self, tmp_path: Path) -> None:
        resp = self._parse(tmp_path, [
            {"type": "mcp_tool_call", "server": "jira", "tool": "search", "status": "completed"},
        ])
        assert resp.ok is True
        assert resp.raw["tools"] == ["jira.search"]

    def test_셸_차단_문구를_blocked에_담는다(self, tmp_path: Path) -> None:
        resp = self._parse(tmp_path, [
            {"type": "command_execution",
             "aggregated_output": "sed: /etc/x: Read-only file system"},
        ])
        assert resp.ok is True
        assert resp.raw["blocked"] == ["shell : Read-only file system"]

    def test_mcp_도구_차단_문구를_blocked에_담는다(self, tmp_path: Path) -> None:
        resp = self._parse(tmp_path, [
            {"type": "mcp_tool_call", "server": "fs", "tool": "write", "status": "completed",
             "output": "patch rejected"},
        ])
        assert resp.raw["blocked"] == ["fs.write : patch rejected"]

    def test_명령줄의_낱말은_차단으로_오탐하지_않는다(self, tmp_path: Path) -> None:
        # A blocked-message phrase inside the searched command string is not a real block.
        resp = self._parse(tmp_path, [
            {"type": "command_execution",
             "command": "grep 'Read-only file system' log.txt",
             "aggregated_output": "no matches"},
        ])
        assert resp.raw["blocked"] == []

    def test_우회_도구가_성공하면_bypass에_담는다(self, tmp_path: Path) -> None:
        resp = self._parse(tmp_path, [
            {"type": "mcp_tool_call", "server": "browser",
             "tool": "browser_run_code_unsafe", "status": "completed"},
        ])
        assert resp.raw["bypass"] == ["browser.browser_run_code_unsafe"]

    def test_우회_도구가_실패하면_bypass가_아니다(self, tmp_path: Path) -> None:
        resp = self._parse(tmp_path, [
            {"type": "mcp_tool_call", "server": "browser",
             "tool": "browser_run_code_unsafe", "status": "failed",
             "error": {"message": "nope"}},
        ])
        assert resp.raw["bypass"] == []

    def test_깨끗한_턴은_신호가_비어_있다(self, tmp_path: Path) -> None:
        resp = self._parse(tmp_path, [
            {"type": "mcp_tool_call", "server": "jira", "tool": "search", "status": "completed"},
        ])
        assert resp.raw["blocked"] == []
        assert resp.raw["bypass"] == []


class Test지침이_비어도_경로_안내는_실린다:
    """The review path calls with an empty system prompt. codex bundles both notes into one
    developer_instructions value, so an empty instruction dropped the notes with it and the turn no
    longer knew which paths it could read.
    """

    def test_지침이_비어도_읽기_경로를_알려_준다(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(
            request(system_prompt="", readable_dirs=(tmp_path / "persona",))
        )
        assert any("읽을 수 있는 자리" in arg for arg in cmd)

    def test_지침이_비어도_바깥_쓰기_수단을_알려_준다(self, tmp_path: Path) -> None:
        profile = profile_with(
            {"type": "codex", "binary": "codex", "model": "gpt-5",
             "options": {"sandbox": "read-only"}},
            tmp_path=tmp_path,
        )
        cmd = CodexEngine(profile, SETTINGS).build_command(request(system_prompt=""))
        assert any("curl" in arg for arg in cmd)

    def test_알릴_것이_없으면_안_붙인다(self, tmp_path: Path) -> None:
        """Passing an empty value would make the CLI open the session with empty instructions."""
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(request(
            system_prompt="", readable_dirs=(), tools=ToolSelection.unrestricted(),
        ))
        assert not any("developer_instructions" in arg for arg in cmd)

    def test_제미나이도_같은_조건에서_알려_준다(self, tmp_path: Path) -> None:
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(
            request(system_prompt="", readable_dirs=(tmp_path / "persona",))
        )
        assert any("읽을 수 있는 자리" in arg for arg in cmd)


class Test실패해도_CLI_가_발행한_값을_보존한다:
    """codex session IDs are issued by the CLI. Dropping one on a failure response loses the rollout
    transcript, because that file is named after the thread ID.
    """

    def _실패줄들(self) -> str:
        return "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "th-1"}),
            json.dumps({"type": "turn.completed",
                        "usage": {"input_tokens": 5, "output_tokens": 6}}),
        ])

    def test_종료코드가_0이_아니어도_세션을_보존한다(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        resp = engine.parse(self._실패줄들(), "터짐", 1)
        assert resp.ok is False
        assert resp.failure_reason == "nonzero_exit"
        assert resp.session_id == "th-1"

    def test_종료코드가_0이_아니어도_사용량을_보존한다(self, tmp_path: Path) -> None:
        """A failed turn still spends tokens; skipping them makes totals smaller than reality."""
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        resp = engine.parse(self._실패줄들(), "터짐", 1)
        assert resp.usage is not None and resp.usage.input_tokens == 5

    def test_뒷줄이_깨져도_앞줄에서_읽은_것은_남긴다(self, tmp_path: Path) -> None:
        """A CLI dying mid-run truncates the last line, which is when the transcript matters most."""
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        stdout = self._실패줄들() + '\n{"type": "item.compl'
        resp = engine.parse(stdout, "", 1)
        assert resp.session_id == "th-1"

    def test_읽을_것이_없으면_그대로_비운다(self, tmp_path: Path) -> None:
        """Do not invent a value that is not in the output."""
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        resp = engine.parse("", "터짐", 1)
        assert resp.session_id is None
        assert resp.usage is None

    def test_이벤트_속_형식이_어긋나도_안_터진다(self, tmp_path: Path) -> None:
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

    def test_세션_ID_가_문자열이_아니면_안_쓴다(self, tmp_path: Path) -> None:
        """Passing a number through would raise a type error downstream."""
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        resp = engine.parse(json.dumps({"type": "thread.started", "thread_id": 7}), "", 0)
        assert resp.session_id is None
        assert resp.failure_reason == "bad_json"

    def test_형식을_못_읽어도_세션은_보존한다(self, tmp_path: Path) -> None:
        """The bad_json verdict stays, but what was already read must not be thrown away."""
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        stdout = json.dumps({"type": "thread.started", "thread_id": "th-1"}) + "\n[1, 2]"
        resp = engine.parse(stdout, "", 0)
        assert resp.failure_reason == "bad_json"
        assert resp.session_id == "th-1"


class TestCodexEngineSessionIdFrom:
    def test_thread_id를_그대로_돌려준다(self, tmp_path: Path) -> None:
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
    def test_readable_paths_note는_경로를_문장으로_만든다(self, tmp_path: Path) -> None:
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        note = engine.readable_paths_note((Path("/a"), Path("/b")))
        assert "/a" in note
        assert "/b" in note

    def test_경로가_없으면_빈_문자열이다(self, tmp_path: Path) -> None:
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        assert engine.readable_paths_note(()) == ""




class TestGeminiEngineBuildCommand:
    def engine(self, tmp_path: Path) -> GeminiEngine:
        return GeminiEngine(gemini_profile(tmp_path), SETTINGS)

    def test_읽기_경로마다_add_dir을_붙인다(self, tmp_path: Path) -> None:
        cmd = self.engine(tmp_path).build_command(request(model="gemini-3.8-flash"))
        positions = [i for i, tok in enumerate(cmd) if tok == "--add-dir"]
        assert len(positions) == 2
        assert cmd[positions[0] + 1] == "/tmp/a"
        assert cmd[positions[1] + 1] == "/tmp/b"

    def test_읽을_경로가_없으면_add_dir도_없다(self, tmp_path: Path) -> None:
        cmd = self.engine(tmp_path).build_command(
            request(model="gemini-3.8-flash", readable_dirs=()),
        )
        assert "--add-dir" not in cmd

    def test_재개는_conversation에_세션_id를_준다(self, tmp_path: Path) -> None:
        cmd = self.engine(tmp_path).build_command(request(model="gemini-3.8-flash", resume=True))
        assert cmd[cmd.index("--conversation") + 1] == "11111111-1111-1111-1111-111111111111"

    def test_새_세션에는_conversation이_없다(self, tmp_path: Path) -> None:
        """agy issues conversation IDs itself and rejects a turn whose --conversation names an unknown ID."""
        cmd = self.engine(tmp_path).build_command(request(model="gemini-3.8-flash", resume=False))
        assert "--conversation" not in cmd

    def test_받는_effort는_low_medium_high_뿐이다(self, tmp_path: Path) -> None:
        """agy rejects xhigh as an invalid --effort."""
        assert GeminiEngine.supported_efforts == ("low", "medium", "high")

    def test_session_id_from은_응답에_없으면_None이다(self, tmp_path: Path) -> None:
        """This is where the placeholder becomes the real conversation ID; returning a value that is
        not there would make the next turn resume a conversation that does not exist.
        """
        engine = self.engine(tmp_path)
        없음 = EngineResponse(
            ok=False, body="", session_id=None, model_actual=None,
            elapsed=0.0, turns=None, usage=None,
        )
        있음 = dataclasses.replace(없음, session_id="conv-9")
        assert engine.session_id_from(없음) is None
        assert engine.session_id_from(있음) == "conv-9"


class TestGemini종료코드:
    """agy --output-format json reports exit 1 together with status=ERROR on failure, and exit 0
    with SUCCESS otherwise. Permission denial also comes back as exit 0, so the exit code only adds
    a condition and never replaces the status check.
    """

    def test_종료코드가_0이_아니면_SUCCESS_라도_실패다(self, tmp_path: Path) -> None:
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        payload = {
            "conversation_id": "c1", "status": "SUCCESS", "response": "답",
            "duration_seconds": 2.0, "num_turns": 1, "usage": {},
        }
        resp = engine.parse(json.dumps(payload), "", 1)
        assert resp.ok is False
        assert resp.failure_reason == "nonzero_exit"
        assert resp.failure_detail.exit_code == 1

    def test_실패로_판정해도_세션과_사용량은_보존한다(self, tmp_path: Path) -> None:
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

    def test_status_가_ERROR_면_그_사유를_유지한다(self, tmp_path: Path) -> None:
        """Overwriting the more specific reason with the exit code would erase the cause."""
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        payload = {"conversation_id": "", "status": "ERROR", "response": "", "error": "모델 없음"}
        resp = engine.parse(json.dumps(payload), "", 1)
        assert resp.failure_reason == "is_error"
        assert resp.body == "모델 없음"

    def test_종료코드가_0이면_지금과_같다(self, tmp_path: Path) -> None:
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        payload = {
            "conversation_id": "c1", "status": "SUCCESS", "response": "답",
            "duration_seconds": 2.0, "num_turns": 1, "usage": {},
        }
        assert engine.parse(json.dumps(payload), "", 0).ok is True


class TestGeminiEngineUsageAndElapsed:
    def test_agy_캐시_읽기_키를_옮기고_생성_키는_판정_불가다(self, tmp_path: Path) -> None:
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

    def test_duration_seconds를_그대로_elapsed로_쓰고_엔진_출처로_표시한다(self, tmp_path: Path) -> None:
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

    def test_duration_seconds_키_자체가_없으면_판정_불가다(self, tmp_path: Path) -> None:
        profile = gemini_profile(tmp_path)
        engine = GeminiEngine(profile, SETTINGS)
        payload = {"conversation_id": "c1", "status": "SUCCESS", "response": "답", "usage": {}}
        resp = engine.parse(json.dumps(payload), "", 0)
        assert resp.elapsed == 0.0
        assert resp.elapsed_source == "unknown"




class TestEngineSwitcher:
    def test_상태_파일이_없으면_전환_아님이다(self, tmp_path: Path) -> None:
        switcher = EngineSwitcher(tmp_path / "engine_state.json")
        assert switcher.is_switched() is False
        assert switcher.is_approved() is False
        assert switcher.load() == {}

    def test_전환은_즉시_기록되고_승인은_아직이다(self, tmp_path: Path) -> None:
        switcher = EngineSwitcher(tmp_path / "engine_state.json")
        switcher.begin_switch("weekly limit · resets 3am", engine_name="codex")
        assert switcher.is_switched() is True
        assert switcher.is_approved() is False

    def test_승인하면_승인_상태가_된다(self, tmp_path: Path) -> None:
        switcher = EngineSwitcher(tmp_path / "engine_state.json")
        switcher.begin_switch("detail", engine_name="codex")
        switcher.approve()
        assert switcher.is_approved() is True

    def test_거부하면_승인_상태가_아니다(self, tmp_path: Path) -> None:
        switcher = EngineSwitcher(tmp_path / "engine_state.json")
        switcher.begin_switch("detail", engine_name="codex")
        switcher.deny()
        assert switcher.is_approved() is False
        assert switcher.load()["approval"] == "denied"

    def test_복구하면_상태_파일이_사라진다(self, tmp_path: Path) -> None:
        path = tmp_path / "engine_state.json"
        switcher = EngineSwitcher(path)
        switcher.begin_switch("detail", engine_name="codex")
        assert path.exists()
        switcher.recover()
        assert not path.exists()
        assert switcher.is_switched() is False

    def test_주기가_지나지_않으면_다시_떠보지_않는다(self, tmp_path: Path) -> None:
        switcher = EngineSwitcher(tmp_path / "engine_state.json", probe_interval_sec=600)
        switcher.begin_switch("detail", engine_name="codex")
        assert switcher.should_probe(switcher.load()["last_probe_at"] + 10) is False

    def test_주기가_지나면_다시_떠본다(self, tmp_path: Path) -> None:
        switcher = EngineSwitcher(tmp_path / "engine_state.json", probe_interval_sec=600)
        switcher.begin_switch("detail", engine_name="codex")
        started_at = switcher.load()["last_probe_at"]
        assert switcher.should_probe(started_at + 601) is True

    def test_떠본_시각을_남기면_다음_판정이_그때부터다(self, tmp_path: Path) -> None:
        switcher = EngineSwitcher(tmp_path / "engine_state.json", probe_interval_sec=600)
        switcher.begin_switch("detail", engine_name="codex")
        switcher.mark_probed(1_000_000.0)
        assert switcher.load()["last_probe_at"] == 1_000_000.0
        assert switcher.should_probe(1_000_000.0 + 10) is False

    def test_한도_안내_문구에_사유를_담는다(self, tmp_path: Path) -> None:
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


class 통과정책(EngineEnvironmentPolicy):
    """Returns the given environment unchanged, for tests that do not check isolation."""

    def __init__(self) -> None:
        super().__init__("test")

    def _base_env(self, source_env: Mapping[str, str]) -> dict[str, str]:
        return dict(source_env)


class TestEngineRunner:
    def test_엔진이_만든_명령을_실행하고_결과를_파싱한다(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = RecordingEngine(profile, SETTINGS)
        calls: list[Any] = []

        def fake_subprocess(cmd, cwd, timeout, env=None):
            calls.append((cmd, cwd, timeout))
            return FakeCompleted(stdout="답변", returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=통과정책())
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

    def test_자식_환경에_턴_마감시각을_싣는다(self, tmp_path: Path) -> None:
        """The Stop hook and Bash guards read the remaining turn time, so the runner puts an
        absolute TURN_DEADLINE[_MONO] in the child environment.
        """
        import time as _time

        profile = claude_profile(tmp_path)
        engine = RecordingEngine(profile, SETTINGS)
        잡힌환경: list[Any] = []

        def fake_subprocess(cmd, cwd, timeout, env=None):
            잡힌환경.append(env)
            return FakeCompleted(stdout="답변", returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=통과정책())
        before = _time.monotonic()
        runner.run(engine, request(), timeout_sec=900.0)
        after = _time.monotonic()

        env = 잡힌환경[0]
        assert "TURN_DEADLINE" in env
        assert "TURN_DEADLINE_MONO" in env
        # The deadline is now plus the limit, so the remaining time must be about the limit.
        remaining = float(env["TURN_DEADLINE_MONO"]) - before
        assert 900.0 <= remaining <= 900.0 + (after - before) + 1.0

    def test_요청의_engine_env_가_claude_허용목록을_거쳐_자식에_실린다(self, tmp_path: Path) -> None:
        """The Stop hook advisor check needs POST_CHANNEL and ADVISOR_CHANNELS in the claude child
        environment, and names outside the allowlist are filtered out.
        """
        from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy

        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        잡힌환경: list[Any] = []

        def fake_subprocess(cmd, cwd, timeout, env=None):
            잡힌환경.append(env)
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

        env = 잡힌환경[0]
        assert env["POST_CHANNEL"] == "C_ADV"
        assert env["ADVISOR_CHANNELS"] == "C_ADV,C_OTHER"
        assert env["CODE_FIRST_CHANNELS"] == "C_CODE"
        assert env["TURN_TIER"] == "owner_trusted"
        assert "NOT_ALLOWED" not in env

    def test_실린_지식이_검수용_파일로_넘어가고_호출_뒤_지워진다(self, tmp_path: Path) -> None:
        """The Stop hook review could not see the knowledge file named in the system prompt, so the
        runner writes the body to a temp file and passes the path in the child environment.
        """
        from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy
        from slack_cli_agent.guard.finish_review import KNOWLEDGE_FILE_ENV

        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        본문: list[str] = []
        경로: list[str] = []

        def fake_subprocess(cmd, cwd, timeout, env=None):
            경로.append(env[KNOWLEDGE_FILE_ENV])
            본문.append(Path(env[KNOWLEDGE_FILE_ENV]).read_text(encoding="utf-8"))
            return FakeCompleted(stdout="답변", returncode=0)

        runner = EngineRunner(
            SETTINGS, subprocess_runner=fake_subprocess,
            environment_policy=ClaudeEnvironmentPolicy("test"), source_env={"PATH": "/bin"},
        )
        runner.run(engine, request(review_knowledge="status 4 = 배송완료"))

        assert 본문 == ["status 4 = 배송완료"]
        assert not Path(경로[0]).exists()

    def test_지식이_없으면_물려받은_검수용_경로도_싣지_않는다(self, tmp_path: Path) -> None:
        from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy
        from slack_cli_agent.guard.finish_review import KNOWLEDGE_FILE_ENV

        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        잡힌환경: list[Any] = []

        def fake_subprocess(cmd, cwd, timeout, env=None):
            잡힌환경.append(env)
            return FakeCompleted(stdout="답변", returncode=0)

        runner = EngineRunner(
            SETTINGS, subprocess_runner=fake_subprocess,
            environment_policy=ClaudeEnvironmentPolicy("test"),
            source_env={"PATH": "/bin", KNOWLEDGE_FILE_ENV: "/tmp/other-call.md"},
        )
        runner.run(engine, request())

        assert KNOWLEDGE_FILE_ENV not in 잡힌환경[0]

    def test_CLI_에_알리는_제한시간이_실제_제한과_같다(self, tmp_path: Path) -> None:
        """agy takes its own limit through --print-timeout. If the runner kills it sooner, the CLI
        is still before its own limit and dies without cleaning up.
        """
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        잡힌명령: list[Any] = []

        def fake_subprocess(cmd, cwd, timeout, env=None):
            잡힌명령.append(cmd)
            return FakeCompleted(stdout=json.dumps(
                {"conversation_id": "c1", "status": "SUCCESS", "response": "답"}
            ), returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=통과정책())
        runner.run(engine, request(), timeout_sec=120.0)
        assert f"{120 - int(GeminiEngine.PRINT_TIMEOUT_MARGIN_SEC)}s" in 잡힌명령[0]

    def test_실수_제한도_CLI_가_먼저_끝나게_자른다(self, tmp_path: Path) -> None:
        """Rounding up would make the CLI finish after the runner, so the kill lands first."""
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        잡힌명령: list[Any] = []

        def fake_subprocess(cmd, cwd, timeout, env=None):
            잡힌명령.append(cmd)
            return FakeCompleted(stdout=json.dumps(
                {"conversation_id": "c1", "status": "SUCCESS", "response": "답"}
            ), returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=통과정책())
        runner.run(engine, request(), timeout_sec=120.5)
        assert f"{120 - int(GeminiEngine.PRINT_TIMEOUT_MARGIN_SEC)}s" in 잡힌명령[0]

    def test_제한을_채워도_원본_요청은_그대로다(self, tmp_path: Path) -> None:
        """The caller reuses the same request, so mutating it would change the second run."""
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)

        def fake_subprocess(cmd, cwd, timeout, env=None):
            return FakeCompleted(stdout=json.dumps(
                {"conversation_id": "c1", "status": "SUCCESS", "response": "답"}
            ), returncode=0)

        요청 = request()
        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=통과정책())
        runner.run(engine, 요청, timeout_sec=120.0)
        assert 요청.timeout_sec is None

    def test_제한을_안_주면_설정값을_알린다(self, tmp_path: Path) -> None:
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        잡힌명령: list[Any] = []

        def fake_subprocess(cmd, cwd, timeout, env=None):
            잡힌명령.append(cmd)
            return FakeCompleted(stdout=json.dumps(
                {"conversation_id": "c1", "status": "SUCCESS", "response": "답"}
            ), returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=통과정책())
        runner.run(engine, request())
        예상 = int(SETTINGS.request_timeout_sec - GeminiEngine.PRINT_TIMEOUT_MARGIN_SEC)
        assert f"{예상}s" in 잡힌명령[0]

    def test_시간초과면_timeout_실패를_돌려준다(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine = RecordingEngine(profile, SETTINGS)

        def fake_subprocess(cmd, cwd, timeout, env=None):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=통과정책())
        resp = runner.run(engine, request())
        assert resp.ok is False
        assert resp.failure_reason == "timeout"
        assert resp.elapsed_source == "runner"

    def test_엔진이_elapsed를_안_채우면_실행기가_벽시계로_채운다(self, tmp_path: Path) -> None:
        """Only a response whose elapsed_source is 'unknown' gets the runner wall clock."""
        profile = claude_profile(tmp_path)
        engine = RecordingEngine(profile, SETTINGS)

        def fake_subprocess(cmd, cwd, timeout, env=None):
            time.sleep(0.05)
            return FakeCompleted(stdout="답변", returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=통과정책())
        resp = runner.run(engine, request())
        assert resp.elapsed_source == "runner"
        assert resp.elapsed >= 0.05

    def test_엔진이_이미_elapsed를_채웠으면_실행기가_안_건드린다(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        engine_response = EngineResponse(
            ok=True, body="답", session_id=None, model_actual=None,
            elapsed=9.9, turns=None, usage=None, elapsed_source=ElapsedSource.ENGINE,
        )
        engine = RecordingEngine(profile, SETTINGS, response=engine_response)

        def fake_subprocess(cmd, cwd, timeout, env=None):
            return FakeCompleted(stdout="{}", returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=통과정책())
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

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=통과정책())
        return FallbackEngine(primary, secondary, switcher, runner), primary, secondary, switcher

    def test_전환_뒤_2차로_도는_요청은_2차_형식의_세션_id를_받는다(self, tmp_path: Path) -> None:
        """The session ID format must belong to the CLI that actually receives the request."""
        fallback, primary, secondary, switcher = self._fallback(tmp_path)
        primary.new_session_id = lambda: "1차-형식"  # type: ignore[method-assign]
        secondary.new_session_id = lambda: "2차-형식"  # type: ignore[method-assign]
        switcher.begin_switch("weekly limit", engine_name="codex")
        switcher.approve()

        fallback.run(request(session_id=None))

        assert [r.session_id for r in secondary.built] == ["2차-형식"]

    def test_프로브는_짧은_제한을_2차에_알린다(self, tmp_path: Path) -> None:
        """A probe runs on the short probe limit; telling the CLI the configured limit instead would
        cut it off before its own limit, with no cleanup.
        """
        fallback, _primary, secondary, switcher = self._fallback(tmp_path)
        switcher.begin_switch("weekly limit", engine_name="codex")

        fallback._probe_secondary(request())

        assert [r.timeout_sec for r in secondary.built] == [FallbackEngine.PROBE_TIMEOUT_SEC]

    def test_승인_뒤_일반_실행은_설정_제한을_알린다(self, tmp_path: Path) -> None:
        fallback, _primary, secondary, switcher = self._fallback(tmp_path)
        switcher.begin_switch("weekly limit", engine_name="codex")
        switcher.approve()

        fallback.run(request())

        assert [r.timeout_sec for r in secondary.built] == [SETTINGS.request_timeout_sec]

    def test_2차_요청에_예산_보고와_MCP_선택이_이어진다(self, tmp_path: Path) -> None:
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

    def test_한도_알림_응답에도_요청_모델이_실린다(self, tmp_path: Path) -> None:
        """Before approval only a notice comes back, but that request is still recorded, so the
        model column must not be empty.
        """
        fallback, _primary, _secondary, switcher = self._fallback(tmp_path)
        switcher.begin_switch("weekly limit", engine_name="codex")

        resp = fallback.run(request(model="claude-opus-5"))

        assert resp.ok is False
        assert resp.model_asked == "claude-opus-5"

    def test_전환_뒤_2차로_도는_요청은_2차의_모델을_받는다(self, tmp_path: Path) -> None:
        """Passing the primary model name to the secondary CLI would name a model that does not exist."""
        fallback, _primary, secondary, switcher = self._fallback(tmp_path)
        switcher.begin_switch("weekly limit", engine_name="codex")
        switcher.approve()

        fallback.run(request(model="claude-sonnet-5"))

        assert [r.model for r in secondary.built] == ["gpt-5.6-sol"]

    def _소유자모델폴백(self, tmp_path: Path):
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
            environment_policy=통과정책(),
        )
        switcher.begin_switch("weekly limit", engine_name="codex")
        switcher.approve()
        return FallbackEngine(primary, secondary, switcher, runner), secondary

    def test_소유자_요청도_2차의_기본_모델을_받는다(self, tmp_path: Path) -> None:
        """The primary runs one model for every requester, so raising only the secondary to the
        owner model would split models by trust level again. Model names differ per engine, so the
        secondary default is used.
        """
        fallback, secondary = self._소유자모델폴백(tmp_path)
        fallback.run(request(model="claude-opus-5", trust_level=TrustLevel.OWNER))
        assert [r.model for r in secondary.built] == ["gpt-5.6-sol"]

    def test_일반_요청은_2차의_일반_모델을_받는다(self, tmp_path: Path) -> None:
        fallback, secondary = self._소유자모델폴백(tmp_path)
        fallback.run(request(model="claude-sonnet-5", trust_level=TrustLevel.GENERAL))
        assert [r.model for r in secondary.built] == ["gpt-5.6-sol"]

    def test_2차에_소유자_모델이_없으면_일반_모델을_쓴다(self, tmp_path: Path) -> None:
        fallback, _primary, secondary, switcher = self._fallback(tmp_path)
        switcher.begin_switch("weekly limit", engine_name="codex")
        switcher.approve()
        fallback.run(request(trust_level=TrustLevel.OWNER))
        assert [r.model for r in secondary.built] == ["gpt-5.6-sol"]

    def test_복구_프로브가_1차로_돌면_1차의_모델을_받는다(self, tmp_path: Path) -> None:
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

    def test_복구_프로브가_1차로_돌면_1차_형식의_세션_id를_받는다(self, tmp_path: Path) -> None:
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

    def test_배치_요청은_복구_프로브를_소비하지_않는다(self, tmp_path: Path) -> None:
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

    def test_사람이_기다리는_요청은_복구_프로브를_쓴다(self, tmp_path: Path) -> None:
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

    def test_평소에는_1차_엔진으로_돈다(self, tmp_path: Path) -> None:
        ok_response = EngineResponse(ok=True, body="1차 응답", session_id="s1",
                                     model_actual=None, elapsed=0, turns=None, usage=None)
        fallback, _primary, secondary, switcher = self._fallback(
            tmp_path, primary_response=ok_response)
        resp = fallback.run(request())
        assert resp.body == "1차 응답"
        assert switcher.is_switched() is False
        assert len(secondary.parsed) == 0

    def test_1차가_한도_소진이면_자동_승인하고_이번_턴부터_2차로_답한다(self, tmp_path: Path) -> None:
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

    def test_2차_확인이_실패하면_승인하지_않고_한도_안내를_낸다(self, tmp_path: Path) -> None:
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

    def test_전환을_시작한_첫_요청도_사람에게_답을_낸다(self, tmp_path: Path) -> None:
        """A primary failure response is private by default, so the request that caused the switch
        would end with no answer at all and the bot would look stuck.

        Checked with an unusable secondary, since a working secondary auto-approves and answers.
        """
        fallback, _primary, _secondary, _switcher = self._인증실패_1차(
            tmp_path, secondary_ok=False)

        resp = fallback.run(request())

        assert resp.user_facing is True
        assert "로그인" in resp.body
        assert resp.failure_reason == EngineSwitcher.AUTH_FAILURE

    def test_1차가_이미_사람에게_낼_답을_냈으면_그대로_쓴다(self, tmp_path: Path) -> None:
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

    def test_전환됐지만_승인_전이면_한도_안내만_낸다(self, tmp_path: Path) -> None:
        fallback, primary, secondary, switcher = self._fallback(tmp_path)
        switcher.begin_switch("weekly limit", engine_name="codex")
        resp = fallback.run(request())
        assert resp.ok is False
        assert resp.failure_reason == "usage_limit"
        assert len(primary.parsed) == 0
        assert len(secondary.parsed) == 0

    def test_승인되면_2차_엔진으로_돈다(self, tmp_path: Path) -> None:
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

    def test_주기가_지나_1차가_돌아왔으면_상태를_지운다(self, tmp_path: Path) -> None:
        recovered = EngineResponse(ok=True, body="다시 됩니다", session_id="s2",
                                   model_actual=None, elapsed=0, turns=None, usage=None)
        fallback, _primary, _secondary, switcher = self._fallback(
            tmp_path, primary_response=recovered)
        switcher.begin_switch("weekly limit", engine_name="codex")
        switcher.mark_probed(switcher.load()["switched_at"] - 700)
        resp = fallback.run(request())
        assert resp.body == "다시 됩니다"
        assert switcher.is_switched() is False


    def _인증실패_1차(self, tmp_path: Path, secondary_ok: bool = True):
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

    def test_실제_codex_실패_출력으로도_전환된다(self, tmp_path: Path) -> None:
        """When a double replaces detect_auth_failure, nothing checks that real stderr wording still
        leads to a switch, so this feeds the stderr codex actually prints.
        """
        codex = CodexEngine(codex_profile(tmp_path), SETTINGS)
        실패 = codex.parse(
            stdout="",
            stderr="ERROR codex_login::auth::manager: Failed to refresh token: "
                   '401 Unauthorized: {"code": "refresh_token_invalidated"}',
            returncode=1,
        )
        probe_ok = EngineResponse(ok=True, body="OK", session_id=None, model_actual=None,
                                  elapsed=0, turns=None, usage=None)
        fallback, primary, _secondary, switcher = self._fallback(
            tmp_path, primary_response=실패, secondary_response=probe_ok)
        primary.detect_auth_failure = codex.detect_auth_failure  # type: ignore[method-assign]

        resp = fallback.run(request())

        assert switcher.reason() == EngineSwitcher.AUTH_FAILURE
        assert switcher.is_approved() is True
        assert resp.ok is True

    def test_로그인이_풀리면_그_요청부터_2차로_답한다(self, tmp_path: Path) -> None:
        """An expired login left the switch waiting for approval even though the secondary answered
        the probe, so every request ended as a notice. Approve automatically, as with a limit.
        """
        fallback, _primary, secondary, switcher = self._인증실패_1차(tmp_path)

        resp = fallback.run(request())

        assert switcher.reason() == EngineSwitcher.AUTH_FAILURE
        assert switcher.is_approved() is True
        assert resp.ok is True and resp.body == "OK"
        assert len(secondary.built) == 2

    def test_1차_로그인이_풀리면_전환_상태를_남긴다(self, tmp_path: Path) -> None:
        """A primary that cannot take any request for a while must trigger a switch even when it is
        not a limit; an expired login had no trigger and never moved to the secondary.
        """
        fallback, _primary, _secondary, switcher = self._인증실패_1차(tmp_path)

        fallback.run(request())

        assert switcher.is_switched() is True
        assert switcher.reason() == EngineSwitcher.AUTH_FAILURE

    def test_로그인이_풀린_전환은_한도와_다른_안내를_낸다(self, tmp_path: Path) -> None:
        """A limit notice reads as something to wait out, so nobody would log in again.

        Checked on the unapproved path, where the secondary is unusable too.
        """
        fallback, _primary, _secondary, _switcher = self._인증실패_1차(
            tmp_path, secondary_ok=False)
        fallback.run(request())

        resp = fallback.run(request())

        assert resp.failure_reason == EngineSwitcher.AUTH_FAILURE
        assert "로그인" in resp.body
        assert "한도" not in resp.body

    def test_로그인_만료가_아닌_실패는_전환_계기가_아니다(self, tmp_path: Path) -> None:
        """Treating every exit 1 as a trigger would switch engines after a single hiccup."""
        failed = EngineResponse(
            ok=False, body="Codex 실행에 실패했습니다.", session_id=None, model_actual=None,
            elapsed=0, turns=None, usage=None, failure_reason="nonzero_exit",
        )
        fallback, _primary, _secondary, switcher = self._fallback(
            tmp_path, primary_response=failed)

        fallback.run(request())

        assert switcher.is_switched() is False

    def test_로그인_만료는_복구_확인_주기가_한도보다_길다(self, tmp_path: Path) -> None:
        """Each probe is a real request, so one person waits out a primary failure per interval, and
        an expired login does not heal with time.
        """
        switcher = EngineSwitcher(tmp_path / "engine_state.json")
        switcher.begin_switch("로그인 만료", engine_name="codex",
                              reason=EngineSwitcher.AUTH_FAILURE)
        시작 = switcher.load()["switched_at"]

        assert switcher.should_probe(시작 + 700) is False
        assert switcher.should_probe(시작 + 3700) is True


class Test코덱스_로그인_만료_검출:
    """The codex CLI exits 1 both for an expired login and for any other failure."""

    def _응답(self, stderr: str) -> tuple[CodexEngine, EngineResponse]:
        engine = CodexEngine(codex_profile(Path("/tmp")), SETTINGS)
        return engine, engine.parse(stdout="", stderr=stderr, returncode=1)

    def test_토큰_폐기_문구가_있으면_인증_실패로_본다(self) -> None:
        engine, resp = self._응답(
            "ERROR codex_login::auth::manager: Failed to refresh token: 401 Unauthorized: "
            '{"code": "refresh_token_invalidated"}'
        )
        assert engine.detect_auth_failure(resp) is not None

    def test_401만_있으면_인증_실패로_보지_않는다(self) -> None:
        """One MCP server returning 401 leaves the codex login itself intact."""
        engine, resp = self._응답(
            "ERROR rmcp::transport::worker: worker quit with fatal: HTTP 401"
        )
        assert engine.detect_auth_failure(resp) is None

    def test_정상_응답은_인증_실패가_아니다(self) -> None:
        engine = CodexEngine(codex_profile(Path("/tmp")), SETTINGS)
        resp = EngineResponse(ok=True, body="답", session_id=None, model_actual=None,
                              elapsed=0, turns=None, usage=None)
        assert engine.detect_auth_failure(resp) is None


class Test엔진환경격리:
    """The runner must restrict the environment handed to an engine subprocess.

    Without that the child inherits the whole parent environment, carrying the Slack token and other
    engines' credentials along with the user's personal settings and sessions.
    """

    def test_정책을_주면_그_결과를_subprocess에_넘긴다(self, tmp_path: Path) -> None:
        seen: dict[str, Any] = {}

        def fake_run(cmd, cwd, timeout, env=None):
            seen["env"] = env
            return FakeCompleted(stdout="{}", returncode=0)

        class 고정정책(EngineEnvironmentPolicy):
            def __init__(self) -> None:
                super().__init__("testbot")

            def _base_env(self, source_env: Mapping[str, str]) -> dict[str, str]:
                return {"PATH": "/usr/bin", "BOT_PROFILE": "testbot"}

        runner = EngineRunner(
            RuntimeSettings(), subprocess_runner=fake_run, environment_policy=고정정책(),
        )
        runner.run(RecordingEngine(claude_profile(tmp_path), SETTINGS), request())
        env = dict(seen["env"])
        env.pop("RIPGREP_CONFIG_PATH", None)
        assert env == {"PATH": "/usr/bin", "BOT_PROFILE": "testbot"}

    def test_정책을_못_만들면_준비_단계_전에_멈춘다(self, tmp_path: Path) -> None:
        """prepare() writes settings files, so checking the policy afterwards would leave files for
        a request that never runs. The failure comes back as a response: a raw raise would leave no
        user-facing notice and no audit record.
        """
        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)  # the profile has no fake block
        runner = EngineRunner(RuntimeSettings(), subprocess_runner=lambda *a, **k: None)
        resp = runner.run(engine, request())
        assert resp.failure_reason == "engine_config"
        assert engine.built == []

    def test_정책을_안_주면_엔진_자신의_정책을_쓴다(self, tmp_path: Path) -> None:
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


class Test엔진호출부품:
    """Wrappers around one engine invocation.

    The pipeline must not know whether a fallback is configured. Calling `EngineRunner.run()`
    directly skips `FallbackEngine.run()`, so a limit never switches engines or records state.
    """

    def test_직접실행은_실행기를_거친다(self, tmp_path: Path) -> None:
        from slack_cli_agent.engine.runner import DirectInvoker

        부른것: list[tuple[Any, Any]] = []
        응답 = EngineResponse(ok=True, body="답", session_id=None, model_actual=None,
                             elapsed=0, turns=None, usage=None)

        class 실행기대역:
            def run(self, engine: Engine, request: EngineRequest,
                    timeout_sec: float | None = None) -> EngineResponse:
                부른것.append((engine, request))
                return 응답

        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        요청 = request()
        # The double does not subclass EngineRunner: this checks delegation through run alone.
        invoker = DirectInvoker(실행기대역(), engine)  # type: ignore[arg-type]
        assert invoker.invoke(요청) is 응답
        assert 부른것 == [(engine, 요청)]

    def _인증실패_실행(self, tmp_path: Path, stderr: str, notify: Any, clock: Any = None) -> Any:
        from slack_cli_agent.engine.runner import DirectInvoker

        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        실패 = engine.parse(stdout="", stderr=stderr, returncode=1)

        class 실행기대역:
            def run(self, engine: Engine, request: EngineRequest,
                    timeout_sec: float | None = None) -> EngineResponse:
                return 실패

        kwargs: dict[str, Any] = {"notify": notify}
        if clock is not None:
            kwargs["clock"] = clock
        return DirectInvoker(실행기대역(), engine, **kwargs)  # type: ignore[arg-type]

    def test_직접실행도_로그인_풀림을_사람에게_보인다(self, tmp_path: Path) -> None:
        """With no fallback a codex exit 1 stayed private and the thread went silent."""
        알림: list[str] = []
        invoker = self._인증실패_실행(
            tmp_path,
            "ERROR: Your access token could not be refreshed because your refresh token "
            "was already used. Please log out and sign in again.",
            알림.append,
        )
        응답 = invoker.invoke(request())
        assert 응답.ok is False
        assert 응답.user_facing is True
        assert 응답.failure_reason == "auth_failure"
        assert "로그인" in 응답.body
        assert len(알림) == 1

    def test_로그인_풀림_알림은_간격_안에서_한_번만_나간다(self, tmp_path: Path) -> None:
        알림: list[str] = []
        시각 = [1000.0]
        invoker = self._인증실패_실행(
            tmp_path, "Please log out and sign in again", 알림.append, clock=lambda: 시각[0]
        )
        invoker.invoke(request())
        시각[0] += 60
        invoker.invoke(request())
        assert len(알림) == 1
        시각[0] += 3600
        invoker.invoke(request())
        assert len(알림) == 2

    def test_다른_실패는_직접실행이_건드리지_않는다(self, tmp_path: Path) -> None:
        알림: list[str] = []
        invoker = self._인증실패_실행(tmp_path, "some other crash", 알림.append)
        응답 = invoker.invoke(request())
        assert 응답.failure_reason == "nonzero_exit"
        assert 응답.user_facing is False
        assert 알림 == []

    def test_폴백실행은_엔진자신의_run_을_부른다(self) -> None:
        """Going through the runner would skip the switch decision."""
        from slack_cli_agent.engine.runner import FallbackInvoker

        부른것: list[Any] = []
        응답 = EngineResponse(ok=True, body="전환된 답", session_id=None, model_actual=None,
                             elapsed=0, turns=None, usage=None)

        class 폴백대역:
            def run(self, request: EngineRequest,
                    origin: CallOrigin = CallOrigin.INTERACTIVE) -> EngineResponse:
                부른것.append(request)
                return 응답

        요청 = request()
        # The double does not subclass FallbackEngine: this checks delegation through run alone.
        invoker = FallbackInvoker(폴백대역())  # type: ignore[arg-type]
        assert invoker.invoke(요청) is 응답
        assert 부른것 == [요청]


class TestUsage직렬화:
    """An audit record is one JSON line, so a Usage field of a non-JSON type loses the whole record
    for that request and fails the request itself.
    """

    def test_audit용_dict는_json으로_바로_직렬화된다(self) -> None:
        usage = Usage.from_native({"input_tokens": 3}, {"input_tokens": "input_tokens"})
        assert json.loads(json.dumps(usage.as_audit_dict()))["input_tokens"] == 3

    def test_판정_불가_필드가_목록으로_남는다(self) -> None:
        usage = Usage.from_native({"input_tokens": 3}, {"input_tokens": "input_tokens"})
        기록 = usage.as_audit_dict()
        assert sorted(기록["unavailable"]) == ["cache_creation_tokens", "cache_read_tokens", "output_tokens"]

    def test_판정_불가가_없으면_빈_목록이다(self) -> None:
        usage = Usage.from_native(
            dict.fromkeys(("input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens"), 1),
            {n: n for n in ("input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens")},
        )
        assert usage.as_audit_dict()["unavailable"] == []


class Test실행_시점에_세션_id를_만든다:
    """A session ID format belongs to the CLI that receives it, and which engine runs a request is
    decided only at call time (fallback switch, recovery probe), so the ID is issued there too.
    A caller minting it in advance would hide a format mismatch.
    """

    def _runner(self) -> EngineRunner:
        def fake_subprocess(cmd, cwd, timeout, env=None):
            return FakeCompleted(stdout="", returncode=0)

        return EngineRunner(SETTINGS, subprocess_runner=fake_subprocess,
                            environment_policy=통과정책())

    def test_비워_보내면_그_엔진이_만든_값이_채워진다(self, tmp_path: Path) -> None:
        engine = RecordingEngine(codex_profile(tmp_path), SETTINGS)
        self._runner().run(engine, request(session_id=None))
        assert [r.session_id for r in engine.built] == ["fake-session"]

    def test_이미_있는_값은_덮어쓰지_않는다(self, tmp_path: Path) -> None:
        """resume continues an existing session, so replacing the id would break the conversation."""
        engine = RecordingEngine(codex_profile(tmp_path), SETTINGS)
        self._runner().run(engine, request(session_id="기존-세션", resume=True))
        assert [r.session_id for r in engine.built] == ["기존-세션"]

    @pytest.mark.parametrize("빈값", [None, ""])
    def test_아직_안_정해졌으면_명령_조립이_막힌다(self, 빈값: str | None) -> None:
        """Calling an engine without EngineRunner skips the place that knows the format.

        An empty string counts too: it reaches the CLI as an empty argument and is harder to trace.
        """
        with pytest.raises(ValueError):
            request(session_id=빈값).require_session_id()


class Test모델도_실행_엔진이_정한다:
    """Model name formats differ per engine, and which engine runs a request is decided only at call
    time, so model=None is resolved there as well.

    These tests read the assembled command line, not the EngineRequest: the request object alone
    does not show whether the filled value is valid for that engine's CLI.
    """

    def _capture(self, engine: Engine, req: EngineRequest) -> list[str]:
        기록: list[list[str]] = []

        def fake_subprocess(cmd, cwd, timeout, env=None):
            기록.append(list(cmd))
            return FakeCompleted(stdout="", returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess,
                              environment_policy=통과정책())
        runner.run(engine, req)
        return 기록[0]

    def _모델인자(self, cmd: list[str], 플래그: str) -> str:
        return cmd[cmd.index(플래그) + 1]

    def test_클로드는_자기_프로필_모델을_받는다(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        cmd = self._capture(engine, request(model=None, workdir=tmp_path))
        assert self._모델인자(cmd, "--model") == "claude-sonnet-5"

    def test_코덱스는_자기_프로필_모델을_받는다(self, tmp_path: Path) -> None:
        profile = profile_with(
            {"type": "codex", "binary": "codex", "model": "gpt-5.6-sol"}, tmp_path=tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        cmd = self._capture(engine, request(model=None, workdir=tmp_path))
        assert self._모델인자(cmd, "-m") == "gpt-5.6-sol"

    def test_제미나이는_자기_프로필_모델을_받는다(self, tmp_path: Path) -> None:
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        cmd = self._capture(engine, request(model=None, workdir=tmp_path))
        assert self._모델인자(cmd, "--model") == "gemini-3.8-flash"

    def test_호출부가_고른_모델은_그대로_간다(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        cmd = self._capture(engine, request(model="claude-opus-5", workdir=tmp_path))
        assert self._모델인자(cmd, "--model") == "claude-opus-5"

    @pytest.mark.parametrize("빈값", [None, ""])
    def test_아직_안_정해졌으면_명령_조립이_막힌다(self, 빈값: str | None) -> None:
        with pytest.raises(ValueError):
            request(model=빈값).require_model()


class Test실패_사유의_진단값:
    """A failure log carrying only the reason and a body length hides the real cause, which sits in
    raw where nobody reads it, so engine-produced values are promoted into the log.

    A value is a number or a word from a fixed list. Character filtering would let an ASCII secret
    through, so this has to be an allowlist rather than a denylist.
    """

    def test_담은_항목만_이름과_함께_나온다(self) -> None:
        assert str(FailureDetail(exit_code=1, code="error_max_turns")) == "exit_code=1 code=error_max_turns"

    def test_안_담은_항목은_빠진다(self) -> None:
        assert str(FailureDetail(exit_code=2)) == "exit_code=2"

    def test_종료코드_0_도_담는다(self) -> None:
        """0 is not a missing value: failing after a clean exit is itself the diagnosis."""
        assert str(FailureDetail(exit_code=0)) == "exit_code=0"

    def test_빈_진단값은_거짓이다(self) -> None:
        assert not FailureDetail()
        assert FailureDetail(exit_code=0)

    def test_빈_진단값은_빈_문자열이_된다(self) -> None:
        assert str(FailureDetail()) == ""

    def test_모르는_낱말은_길이만_남긴다(self) -> None:
        """Conversation text put in an enum slot by the CLI must not leak out."""
        assert str(FailureDetail(code="내부 대화 내용 유출")) == "code=unknown:11"

    def test_ASCII_비밀값도_길이만_남긴다(self) -> None:
        assert str(FailureDetail(code="xoxb-1234567890-abcdef")) == "code=unknown:22"

    def test_경로도_길이만_남긴다(self) -> None:
        assert str(FailureDetail(code="/Users/example/비밀/파일.md")) == "code=unknown:23"

    def test_아는_낱말은_그대로_남긴다(self) -> None:
        assert str(FailureDetail(code="SUCCESS")) == "code=SUCCESS"

    def test_클로드_비정상_종료는_종료코드를_담는다(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        assert str(engine.parse("이상한 출력", "에러", 3).failure_detail) == "exit_code=3"

    def test_클로드_is_error_는_subtype_을_담는다(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = {"type": "result", "is_error": True, "subtype": "error_max_turns"}
        assert str(engine.parse(json.dumps(payload), "", 0).failure_detail) == "code=error_max_turns"

    def test_클로드_빈_응답도_진단값을_남긴다(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = {"type": "result", "result": "   ", "session_id": "s1"}
        나온것 = engine.parse(json.dumps(payload), "", 0)
        assert 나온것.failure_reason == "empty_response"
        assert 나온것.failure_detail

    def test_코덱스_비정상_종료는_종료코드를_담는다(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        assert str(engine.parse("", "실패", 7).failure_detail) == "exit_code=7"

    def test_제미나이_실패_상태는_status_를_담는다(self, tmp_path: Path) -> None:
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        payload = {"status": "ERROR", "error": "사용자 대화가 섞일 수 있는 문구"}
        assert str(engine.parse(json.dumps(payload), "", 0).failure_detail) == "code=ERROR"

    def test_제미나이_빈_응답도_진단값을_남긴다(self, tmp_path: Path) -> None:
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        payload = {"status": "SUCCESS", "response": "  "}
        나온것 = engine.parse(json.dumps(payload), "", 0)
        assert 나온것.failure_reason == "empty_response"
        assert 나온것.failure_detail

    def test_수치_자리에_문자열을_못_넣는다(self) -> None:
        """Type annotations stop nothing at runtime; without this check FailureDetail is advice,
        not a boundary.
        """
        with pytest.raises(TypeError):
            FailureDetail(exit_code="대화 내용")  # type: ignore[arg-type]

    def test_수치_자리에_참거짓을_못_넣는다(self) -> None:
        with pytest.raises(TypeError):
            FailureDetail(stdout_chars=True)  # type: ignore[arg-type]

    def test_낱말_자리에_문자열이_아닌_것을_못_넣는다(self) -> None:
        with pytest.raises(TypeError):
            FailureDetail(code=123)  # type: ignore[arg-type]

    def test_응답의_진단값_자리에_문자열을_못_넣는다(self) -> None:
        with pytest.raises(TypeError):
            EngineResponse(
                ok=False, body="", session_id=None, model_actual=None, elapsed=0.0,
                turns=None, usage=None, failure_detail="xoxb-비밀",  # type: ignore[arg-type]
            )

    def test_성공한_응답에는_진단값이_없다(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = {"type": "result", "result": "답", "session_id": "s1"}
        assert not engine.parse(json.dumps(payload), "", 0).failure_detail




class Test엔진_stdout에서_도구_이름을_읽는다:
    """codex carries the tool name in item.type of item.started/item.completed, agy in
    step_update.tool_name.
    """

    def codex(self, tmp_path: Path) -> CodexEngine:
        return CodexEngine(profile_with({"type": "codex", "binary": "codex", "model": "gpt-5"},
                                        tmp_path=tmp_path), SETTINGS)

    def gemini(self, tmp_path: Path) -> GeminiEngine:
        return GeminiEngine(gemini_profile(tmp_path), SETTINGS)

    def test_codex는_item_started의_item_type을_낸다(self, tmp_path: Path) -> None:
        line = json.dumps({"type": "item.started",
                           "item": {"id": "item_1", "type": "command_execution", "command": "ls"}})
        assert self.codex(tmp_path).progress_tool_name(line) == "command_execution"

    def test_codex는_item_completed도_읽는다(self, tmp_path: Path) -> None:
        line = json.dumps({"type": "item.completed", "item": {"type": "file_change"}})
        assert self.codex(tmp_path).progress_tool_name(line) == "file_change"

    def test_codex는_도구가_아닌_이벤트에_빈_값을_낸다(self, tmp_path: Path) -> None:
        engine = self.codex(tmp_path)
        assert engine.progress_tool_name(json.dumps({"type": "turn.started"})) == ""
        assert engine.progress_tool_name(json.dumps({"type": "thread.started", "thread_id": "x"})) == ""

    def test_gemini는_도구_단계의_tool_name을_낸다(self, tmp_path: Path) -> None:
        line = json.dumps({"event": "step_update",
                           "step_update": {"step_type": "tool", "tool_name": "run_command"}})
        assert self.gemini(tmp_path).progress_tool_name(line) == "run_command"

    def test_gemini는_모르는_단계에_빈_값을_낸다(self, tmp_path: Path) -> None:
        """Other step types do not say what is going on, so no name is reported for them."""
        engine = self.gemini(tmp_path)
        line = json.dumps({"event": "step_update", "step_update": {"step_type": "plan"}})
        assert engine.progress_tool_name(line) == ""
        assert engine.progress_tool_name(json.dumps({"event": "init", "init": {"tools": ["a"]}})) == ""

    @pytest.mark.parametrize("line", ["", "   ", "{깨진", "[]", "null"])
    def test_형식이_깨진_줄은_빈_값이다(self, tmp_path: Path, line: str) -> None:
        assert self.codex(tmp_path).progress_tool_name(line) == ""
        assert self.gemini(tmp_path).progress_tool_name(line) == ""

    def test_클로드는_stdout_스트리밍_대상이_아니다(self, tmp_path: Path) -> None:
        """A hook process writes claude's progress log, so also reading stdout would record each
        call twice.
        """
        assert ClaudeEngine(claude_profile(tmp_path), SETTINGS).streams_progress is False
        assert self.codex(tmp_path).streams_progress is True
        assert self.gemini(tmp_path).streams_progress is True


class Test실행기가_진행_로그를_스트리밍으로_쓴다:
    def test_도구_이름을_진행_로그에_한_줄씩_쓴다(self, tmp_path: Path) -> None:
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

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=통과정책())
        resp = runner.run(engine, request(progress_log=log, model="gpt-5"))
        assert resp.ok is True
        written = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        assert written == [{"tool": "command_execution"}, {"tool": "web_search"},
                           {"tool": "agent_message"}]

    def test_진행_로그가_없으면_스트리밍을_안_건다(self, tmp_path: Path) -> None:
        """With progress display off there is nowhere to write, so stdout is not tapped."""
        engine = CodexEngine(profile_with({"type": "codex", "binary": "codex", "model": "gpt-5"},
                                          tmp_path=tmp_path), SETTINGS)
        받은것: list[Any] = []

        def fake_subprocess(cmd, cwd, timeout, env=None, **kwargs):
            받은것.append(kwargs)
            return FakeCompleted(stdout=json.dumps(
                {"type": "item.completed", "item": {"type": "agent_message", "text": "답"}}),
                returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=통과정책())
        runner.run(engine, request(progress_log=None, model="gpt-5"))
        assert 받은것 == [{}]

    def test_스트리밍을_안_하는_엔진에는_안_건다(self, tmp_path: Path) -> None:
        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        받은것: list[Any] = []

        def fake_subprocess(cmd, cwd, timeout, env=None, **kwargs):
            받은것.append(kwargs)
            return FakeCompleted(stdout="답변", returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=통과정책())
        runner.run(engine, request(progress_log=tmp_path / "p.jsonl"))
        assert 받은것 == [{}]

    def test_진행_로그를_못_써도_실행은_계속한다(self, tmp_path: Path) -> None:
        """Progress display is auxiliary: an unwritable line is dropped and the answer still goes out."""
        engine = CodexEngine(profile_with({"type": "codex", "binary": "codex", "model": "gpt-5"},
                                          tmp_path=tmp_path), SETTINGS)
        answer = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "답"}})

        def fake_subprocess(cmd, cwd, timeout, env=None, on_stdout_line=None):
            assert on_stdout_line is not None
            on_stdout_line(json.dumps({"type": "item.started", "item": {"type": "web_search"}}) + "\n")
            return FakeCompleted(stdout=answer, returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=통과정책())
        # The directory does not exist, so the append fails.
        resp = runner.run(engine, request(progress_log=tmp_path / "없는자리" / "p.jsonl", model="gpt-5"))
        assert resp.ok is True
        assert resp.body == "답"


class Test제미나이가_답을_쓰는_구간도_표시한다:
    """A long stretch of writing an answer without calling a tool showed no progress at all.

    codex already reports that stretch as agent_message, so the two are matched.
    """

    def engine(self, tmp_path: Path) -> GeminiEngine:
        return GeminiEngine(gemini_profile(tmp_path), SETTINGS)

    def 줄(self, step: dict[str, Any]) -> str:
        return json.dumps({"event": "step_update", "step_update": step})

    def test_agent_response_단계를_낸다(self, tmp_path: Path) -> None:
        line = self.줄({"step_type": "agent_response", "text_delta": "답의 한 조각"})
        assert self.engine(tmp_path).progress_tool_name(line) == "agent_response"

    def test_도구_단계는_그대로_도구_이름이다(self, tmp_path: Path) -> None:
        """Adding the answer-writing step must not shadow the tool-name path."""
        line = self.줄({"step_type": "tool", "tool_name": "run_command"})
        assert self.engine(tmp_path).progress_tool_name(line) == "run_command"

    def test_모르는_단계는_안_낸다(self, tmp_path: Path) -> None:
        line = self.줄({"step_type": "plan", "text_delta": "..."})
        assert self.engine(tmp_path).progress_tool_name(line) == ""


class Test제미나이_스트리밍_출력:
    """Progress steps have to arrive while events run, and --output-format json only emits one blob
    at the end. stream-json carries the same payload in a final result event.
    """

    def engine(self, tmp_path: Path) -> GeminiEngine:
        return GeminiEngine(gemini_profile(tmp_path), SETTINGS)

    def 성공_payload(self) -> dict[str, Any]:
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

    def test_명령이_stream_json을_쓴다(self, tmp_path: Path) -> None:
        cmd = self.engine(tmp_path).build_command(request(model="gemini-3.8-flash"))
        assert cmd[cmd.index("--output-format") + 1] == "stream-json"

    def test_result_이벤트에서_답을_읽는다(self, tmp_path: Path) -> None:
        resp = self.engine(tmp_path).parse(self.stream(self.성공_payload()), "", 0)
        assert resp.ok is True
        assert resp.body == "답"
        assert resp.session_id == "c1"
        assert resp.turns == 1
        assert resp.usage is not None and resp.usage.input_tokens == 5
        assert resp.elapsed == 2.0
        assert resp.elapsed_source == "engine"

    def test_result_이벤트의_실패도_그대로_읽는다(self, tmp_path: Path) -> None:
        payload = {"conversation_id": "", "status": "ERROR", "response": "", "error": "모델 없음"}
        resp = self.engine(tmp_path).parse(self.stream(payload), "", 1)
        assert resp.ok is False
        assert resp.failure_reason == "is_error"
        assert resp.body == "모델 없음"

    def test_한_덩어리_json도_계속_읽는다(self, tmp_path: Path) -> None:
        """Fallback: the answer must still come out if stream-json stops being available."""
        resp = self.engine(tmp_path).parse(json.dumps(self.성공_payload()), "", 0)
        assert resp.ok is True
        assert resp.body == "답"

    def test_result_이벤트가_없으면_형식_실패다(self, tmp_path: Path) -> None:
        """Output truncated mid-run: reading progress events alone as success would send an empty answer."""
        partial = json.dumps({"event": "step_update",
                              "step_update": {"step_type": "tool", "tool_name": "run_command"}}) + "\n"
        resp = self.engine(tmp_path).parse(partial, "", 0)
        assert resp.ok is False
        assert resp.failure_reason == "bad_json"

    def test_마지막_result_이벤트를_쓴다(self, tmp_path: Path) -> None:
        first = {"conversation_id": "c0", "status": "ERROR", "response": "", "error": "옛것"}
        text = self.stream(first) + json.dumps(
            {"event": "result", "result": self.성공_payload()}) + "\n"
        resp = self.engine(tmp_path).parse(text, "", 0)
        assert resp.ok is True
        assert resp.body == "답"


class Test실제로_돈_모델을_읽는다:
    """The claude result event has no `model` key, only the per-model usage table modelUsage, so the
    model that ran is the entry with the most output tokens.
    """

    def _payload(self, **extra: Any) -> dict[str, Any]:
        return {"result": "답", "session_id": "s1", "is_error": False, **extra}

    def test_modelUsage_에서_고른다(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = self._payload(modelUsage={"claude-sonnet-5": {"outputTokens": 4}})
        assert engine.parse(json.dumps(payload), "", 0).model_actual == "claude-sonnet-5"

    def test_여러_모델이_있으면_출력_토큰이_가장_많은_쪽이다(self, tmp_path: Path) -> None:
        """Changing model inside a resumed session puts both entries in the table."""
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = self._payload(modelUsage={
            "claude-haiku-4-5": {"outputTokens": 3},
            "claude-opus-5": {"outputTokens": 90},
        })
        assert engine.parse(json.dumps(payload), "", 0).model_actual == "claude-opus-5"

    def test_표가_없으면_None_이다(self, tmp_path: Path) -> None:
        """Filling in the requested model would make "it matched" and "it was unknown" identical in
        the record forever.
        """
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        assert engine.parse(json.dumps(self._payload()), "", 0).model_actual is None
        assert engine.parse(json.dumps(self._payload(modelUsage={})), "", 0).model_actual is None

    def test_표가_사전이_아니면_None_이다(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = self._payload(modelUsage=["claude-sonnet-5"])
        assert engine.parse(json.dumps(payload), "", 0).model_actual is None

    def test_값이_사전이_아닌_항목도_견딘다(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = self._payload(modelUsage={"a": None, "b": {"outputTokens": 1}})
        assert engine.parse(json.dumps(payload), "", 0).model_actual == "b"

    def test_하나뿐이면_토큰이_0_이어도_그것이다(self, tmp_path: Path) -> None:
        """Appearing in the table is itself the record that the model ran."""
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = self._payload(modelUsage={"claude-opus-5": {}})
        assert engine.parse(json.dumps(payload), "", 0).model_actual == "claude-opus-5"

    def test_여럿인데_최대가_0_이면_None_이다(self, tmp_path: Path) -> None:
        """The data cannot tell which one answered, and picking by insertion order would record a
        wrong value as certain.
        """
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = self._payload(modelUsage={"a": {}, "b": {"outputTokens": 0}})
        assert engine.parse(json.dumps(payload), "", 0).model_actual is None

    def test_최대가_동률이면_None_이다(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = self._payload(modelUsage={
            "a": {"outputTokens": 5}, "b": {"outputTokens": 5},
        })
        assert engine.parse(json.dumps(payload), "", 0).model_actual is None

    def test_토큰이_숫자가_아니면_요청이_안_깨진다(self, tmp_path: Path) -> None:
        """The table comes from the CLI, so raising here would lose a response that already arrived."""
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = self._payload(modelUsage={
            "a": {"outputTokens": "unknown"}, "b": {"outputTokens": 2},
        })
        resp = engine.parse(json.dumps(payload), "", 0)
        assert resp.ok is True
        assert resp.model_actual == "b"


class Test요청_모델도_실행기가_찍는다:
    """A caller that does not hold the engine cannot resolve the requested model and would put the
    actual model in the requested column, so the runner stamps it once alongside the engine name.
    """

    def _실행기(self, stdout: str = "답변") -> Any:
        def fake_subprocess(cmd, cwd, timeout, env=None):
            return FakeCompleted(stdout=stdout, returncode=0)

        return EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=통과정책())

    def test_요청한_모델이_응답에_실린다(self, tmp_path: Path) -> None:
        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        resp = self._실행기().run(engine, request(model="claude-opus-5"))
        assert resp.model_asked == "claude-opus-5"

    def test_요청이_비면_엔진이_정한_모델이_실린다(self, tmp_path: Path) -> None:
        """What the runner fills in is what actually ran; recording the caller's empty value would
        leave the model column blank.
        """
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        resp = self._실행기('{"result": "답", "is_error": false}').run(engine, request(model=""))
        assert resp.model_asked == engine.spec.model

    def test_시간초과_응답에도_실린다(self, tmp_path: Path) -> None:
        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)

        def fake_subprocess(cmd, cwd, timeout, env=None):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=통과정책())
        resp = runner.run(engine, request(model="claude-opus-5"))
        assert resp.model_asked == "claude-opus-5"


class Test셸이_붙는_엔진에_바깥_쓰기_수단을_알려_준다:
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

    def test_클로드는_안_붙인다(self, tmp_path: Path) -> None:
        """The tool list is the permission, so claude never attempts what it does not have."""
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        assert engine.write_paths_note(request()) == ""

    def test_샌드박스가_쓰기를_막으면_붙인다(self, tmp_path: Path) -> None:
        note = self._codex(tmp_path, sandbox="read-only").write_paths_note(request())
        assert "셸" in note and "curl" in note

    def test_샌드박스가_안_막으면_안_붙인다(self, tmp_path: Path) -> None:
        """Claiming a block that never happens would stop work that is actually allowed."""
        engine = self._codex(tmp_path, sandbox="danger-full-access")
        assert engine.write_paths_note(request(tools=ToolSelection.unrestricted())) == ""

    def test_이번_턴에_허용된_도구를_적는다(self, tmp_path: Path) -> None:
        note = self._codex(tmp_path, sandbox="read-only").write_paths_note(
            request(tools=ToolSelection.allow(["mcp__x__post", "Read"]))
        )
        assert "mcp__x__post" in note

    def test_도구가_없으면_없다고_적는다(self, tmp_path: Path) -> None:
        note = self._codex(tmp_path, sandbox="read-only").write_paths_note(
            request(tools=ToolSelection.forbid_all())
        )
        assert "없다" in note

    def test_제한이_없으면_붙은_서버를_적는다(self, tmp_path: Path) -> None:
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

    def test_약속과_실행이_어긋나지_않게_못박는다(self, tmp_path: Path) -> None:
        note = self._codex(tmp_path, sandbox="read-only").write_paths_note(request())
        assert "도구 응답" in note

    def test_제미나이는_격리가_없어_안_붙인다(self, tmp_path: Path) -> None:
        """agy has no --sandbox and runs only with --dangerously-skip-permissions,
        so a profile sandbox never reaches the command and announcing a block would be false.
        """
        engine = GeminiEngine(gemini_profile(tmp_path, options={"sandbox": "read-only"}), SETTINGS)
        assert engine.write_paths_note(request()) == ""

    def test_제미나이_조립에도_같은_문장이_실린다(self, tmp_path: Path) -> None:
        """Keeps one copy of the wording for the day isolation is turned on."""

        class 격리된제미나이(GeminiEngine):
            def blocks_outbound_writes(self, request: EngineRequest) -> bool:
                return True

        engine = 격리된제미나이(gemini_profile(tmp_path), SETTINGS)
        assert "curl" in " ".join(engine.build_command(request()))
        assert engine.write_paths_note(request()) == self._codex(
            tmp_path, sandbox="read-only"
        ).write_paths_note(request())

    def test_네트워크가_열려_있으면_안_붙인다(self, tmp_path: Path) -> None:
        """workspace-write reaches outward once the profile opens network, so claiming a block would
        stop work that is allowed.
        """
        engine = self._codex(tmp_path, sandbox="workspace-write", network=True)
        assert engine.write_paths_note(request(tools=ToolSelection.unrestricted())) == ""

    def test_workspace_write_는_기본으로_막힌다(self, tmp_path: Path) -> None:
        engine = self._codex(tmp_path, sandbox="workspace-write")
        assert "curl" in engine.write_paths_note(request())

    def test_읽기전용은_network_를_열어도_막힌다(self, tmp_path: Path) -> None:
        """The network_access key only applies to the workspace-write sandbox."""
        engine = self._codex(tmp_path, sandbox="read-only", network=True)
        assert "curl" in engine.write_paths_note(request())

    def test_꺼진_서버는_목록에_없다(self, tmp_path: Path) -> None:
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

    def test_이어가는_턴에도_실린다(self, tmp_path: Path) -> None:
        """codex cannot change developer_instructions on resume, so instructions go in the prompt;
        leaving the note out of it dropped the notice from the second message of a thread on.
        """
        engine = self._codex(tmp_path, sandbox="read-only")
        cmd = engine.build_command(request(resume=True, session_id="S1"))
        assert "curl" in cmd[-1]

    def test_이어가는_턴의_바이트가_footprint_에_잡힌다(self, tmp_path: Path) -> None:
        """Bytes that are actually sent but not counted make the budget look smaller than it is."""
        요청 = request(resume=True, session_id="S1", tools=ToolSelection.unrestricted())
        막힌쪽 = self._codex(tmp_path, sandbox="read-only")
        열린쪽 = self._codex(tmp_path, sandbox="danger-full-access")
        차이 = (
            막힌쪽.footprint_for(요청).adapter_added_bytes
            - 열린쪽.footprint_for(요청).adapter_added_bytes
        )
        assert 차이 == len(막힌쪽.write_paths_note(요청).encode())

    def test_시스템_지침에_실린다(self, tmp_path: Path) -> None:
        """Building the note and putting it in the prompt are two different things."""
        engine = self._codex(tmp_path, sandbox="read-only")
        붙은것 = engine._session_path_note(request())
        assert "curl" in 붙은것


class Test덧씌움의_deny_축소는_병합_결과로_판정한다:
    """Judging per file would block a legitimate narrowing.

    Emptying deny in the overlay while the common file still denies is something an operator may do,
    and the turn still runs with the common deny. Remembering each file separately would treat that
    as an exception.
    """

    @staticmethod
    def 공통(profile, 내용: dict) -> None:
        TestClaudeEngineBuildCommand.기본_settings를_쓴다(profile, 내용)

    @staticmethod
    def 덧씌움(profile, 수준: str, 내용: dict) -> None:
        TestClaudeEngineBuildCommand.덧씌움을_쓴다(profile, 수준, 내용)

    def test_덧씌움의_deny_를_비워도_공통에_남으면_통과한다(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        self.공통(profile, {"permissions": {"deny": ["공통"]}})
        self.덧씌움(profile, "general", {"permissions": {"deny": ["일반만"]}})
        engine = ClaudeEngine(profile, SETTINGS)
        engine.build_command(request(trust_level=TrustLevel.GENERAL))

        self.덧씌움(profile, "general", {"permissions": {"deny": []}})
        cmd = engine.build_command(request(trust_level=TrustLevel.GENERAL))
        assert json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"] == ["공통"]

    def test_병합_결과의_deny_가_비면_ConfigError_다(self, tmp_path: Path) -> None:
        """That is not narrowing but removal: a turn with no deny at all must be stopped."""
        profile = claude_profile(tmp_path)
        self.공통(profile, {"permissions": {"deny": ["공통"]}})
        self.덧씌움(profile, "general", {"permissions": {"deny": ["일반만"]}})
        engine = ClaudeEngine(profile, SETTINGS)
        engine.build_command(request(trust_level=TrustLevel.GENERAL))

        self.공통(profile, {"permissions": {"deny": []}})
        self.덧씌움(profile, "general", {"permissions": {"deny": []}})
        with pytest.raises(ConfigError, match="deny"):
            engine.build_command(request(trust_level=TrustLevel.GENERAL))

    def test_신뢰_수준마다_따로_기억한다(self, tmp_path: Path) -> None:
        """A merge result is a different document per trust level, so a general request must not
        become an exception when only owner carries deny.
        """
        profile = claude_profile(tmp_path)
        self.공통(profile, {"env": {"A": "1"}})
        self.덧씌움(profile, "owner", {"permissions": {"deny": ["소유자만"]}})
        engine = ClaudeEngine(profile, SETTINGS)
        engine.build_command(request(trust_level=TrustLevel.OWNER))
        cmd = engine.build_command(request(trust_level=TrustLevel.GENERAL))
        assert "--settings" in cmd

    def test_사라진_파일은_여전히_거부한다(self, tmp_path: Path) -> None:
        """Moving the verdict to the merge result keeps the missing-file verdict per file."""
        profile = claude_profile(tmp_path)
        self.공통(profile, {"permissions": {"deny": ["공통"]}})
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


class Test설정_예외는_응답이_된다:
    """build_command sat outside the try, so a ConfigError went straight through the runner.

    Without a response neither the switch decision nor any user-facing message runs.
    """

    def _runner(self):
        def fake_subprocess(cmd, cwd, timeout, env=None):
            raise AssertionError("명령을 못 만들었는데 실행했다")

        return EngineRunner(SETTINGS, subprocess_runner=fake_subprocess,
                            environment_policy=통과정책())

    def test_명령_조립의_ConfigError_는_실패_응답이_된다(self, tmp_path: Path) -> None:
        engine = ConfigErrorEngine(claude_profile(tmp_path), SETTINGS)
        resp = self._runner().run(engine, request())
        assert resp.ok is False
        assert resp.failure_reason == "engine_config"

    def test_준비_단계의_ConfigError_도_실패_응답이_된다(self, tmp_path: Path) -> None:
        engine = PrepareErrorEngine(claude_profile(tmp_path), SETTINGS)
        resp = self._runner().run(engine, request())
        assert resp.failure_reason == "engine_config"

    def test_사람에게_보일_문구에_원인이_담긴다(self, tmp_path: Path) -> None:
        """The answer must say which file the operator has to restore."""
        engine = ConfigErrorEngine(claude_profile(tmp_path), SETTINGS)
        resp = self._runner().run(engine, request())
        assert resp.user_facing is True
        assert "없다.json" in resp.body

    def test_어느_엔진이_막혔는지_남긴다(self, tmp_path: Path) -> None:
        engine = ConfigErrorEngine(claude_profile(tmp_path), SETTINGS)
        resp = self._runner().run(engine, request())
        assert resp.engine == "설정오류"

    def test_설정_오류로_엔진을_전환하지_않는다(self, tmp_path: Path) -> None:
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
                              environment_policy=통과정책())
        fallback = FallbackEngine(primary, secondary, switcher, runner)

        resp = fallback.run(request())
        assert resp.failure_reason == "engine_config"
        assert switcher.load() == {}
        assert secondary.built == []


    def test_환경정책_조회의_ConfigError_도_실패_응답이_된다(self, tmp_path: Path) -> None:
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


class Test엔진_상태_초기화_진입점:
    """Rebuilding Application inside one process leaves the earlier reads cached, so the engine side
    exposes a reset entry point.
    """

    def test_초기화하면_판독_기록이_비워진다(self, tmp_path: Path) -> None:
        from slack_cli_agent.engine.claude_settings import load_settings_file
        from slack_cli_agent.engine.lifecycle import reset_engine_state

        path = tmp_path / "s.json"
        path.write_text('{"permissions": {"deny": ["Bash"]}}', encoding="utf-8")
        load_settings_file(path)
        path.unlink()
        reset_engine_state()
        assert load_settings_file(path) == {}

    def test_초기화는_병합_판정_기억도_비운다(self, tmp_path: Path) -> None:
        from slack_cli_agent.engine.lifecycle import reset_engine_state

        profile = claude_profile(tmp_path)
        TestClaudeEngineBuildCommand.기본_settings를_쓴다(
            profile, {"permissions": {"deny": ["공통"]}}
        )
        engine = ClaudeEngine(profile, SETTINGS)
        engine.build_command(request(trust_level=TrustLevel.GENERAL))
        TestClaudeEngineBuildCommand.기본_settings를_쓴다(profile, {"env": {"A": "1"}})
        reset_engine_state()
        assert "--settings" in engine.build_command(request(trust_level=TrustLevel.GENERAL))


class Test보장_조회는_MCP_서버를_밝혀야_한다:
    """Without the servers claude reports an exact allowlist, but a real request may be scoped per
    server, so the answer would overstate the restriction.
    """

    def test_서버를_안_넘기면_거부한다(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        with pytest.raises(TypeError):
            ClaudeEngine.configured_capabilities(profile.primary_engine)  # type: ignore[call-arg]

    def test_코덱스도_같은_계약이다(self, tmp_path: Path) -> None:
        profile = codex_profile(tmp_path)
        with pytest.raises(TypeError):
            CodexEngine.configured_capabilities(profile.primary_engine)  # type: ignore[call-arg]

    def test_빈_사전은_명시한_없음이라_받는다(self, tmp_path: Path) -> None:
        profile = claude_profile(tmp_path)
        보장 = ClaudeEngine.configured_capabilities(profile.primary_engine, {})
        assert 보장.tool_restriction is ToolRestriction.EXACT_ALLOWLIST


class Test모델별_사용량_표를_보존한다:
    """model_actual keeps one model only, which dropped the tokens and cost of an advisor model from
    the audit record, so the whole table rides on the response.
    """

    def _payload(self, **extra: Any) -> dict[str, Any]:
        return {"result": "답", "session_id": "s1", "is_error": False, **extra}

    def test_조언자_모델까지_모든_행과_비용을_싣는다(self, tmp_path: Path) -> None:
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

    def test_비용이_없으면_0_이_아니라_None_이다(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = self._payload(modelUsage={"m": {"outputTokens": "x", "costUSD": "?"}})
        row = engine.parse(json.dumps(payload), "", 0).model_usage["m"]
        assert row.output_tokens == 0
        assert row.cost_usd is None

    def test_표가_없으면_None_이다(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        assert engine.parse(json.dumps(self._payload()), "", 0).model_usage is None
        bad = self._payload(modelUsage={"a": None})
        assert engine.parse(json.dumps(bad), "", 0).model_usage is None

    def test_실패한_실행도_싣는다(self, tmp_path: Path) -> None:
        """A failed turn still spends tokens."""
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        payload = {"is_error": True, "subtype": "error_max_turns", "session_id": "s1",
                   "modelUsage": {"m": {"outputTokens": 7, "costUSD": 0.01}}}
        resp = engine.parse(json.dumps(payload), "", 1)
        assert resp.ok is False
        assert resp.model_usage["m"].output_tokens == 7
        empty = engine.parse(json.dumps(self._payload(result="", modelUsage={"m": {}})), "", 0)
        assert empty.ok is False and "m" in empty.model_usage
