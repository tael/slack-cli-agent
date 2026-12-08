"""One place decides the execution guarantees attached to a request.

The criterion is whether the engine must actually enforce the tool permission given to this
request, not the trust tier or how risky the wording is. The only control surface is channel
settings and the task kind.
"""

from __future__ import annotations

import pytest

from slack_cli_agent.auth.execution_policy import NO_TOOLS_POLICY, ExecutionPolicy
from slack_cli_agent.config.channel import (
    TOOL_ENFORCEMENT_AUDITED,
    TOOL_ENFORCEMENT_STRICT,
    ChannelConfig,
)
from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.engine.capability import ToolRestriction
from slack_cli_agent.engine.tool_selection import ToolSelection


def 채널(**kw: object) -> ChannelConfig:
    return ChannelConfig(channel_id="C1", **kw)  # type: ignore[arg-type]


class Test기본은_감사_완화다:
    def test_채널_설정이_없으면_완화를_허용한다(self) -> None:
        요구 = ExecutionPolicy().requirements_for(config=None, tools=ToolSelection.allow(["Read"]))
        assert 요구.tool_restriction is ToolRestriction.EXACT_ALLOWLIST
        assert 요구.downgradable_axes == frozenset({"tool_restriction"})

    def test_audited_채널도_같다(self) -> None:
        요구 = ExecutionPolicy().requirements_for(
            config=채널(tool_enforcement=TOOL_ENFORCEMENT_AUDITED), tools=ToolSelection.allow(["Read"])
        )
        assert 요구.downgradable_axes == frozenset({"tool_restriction"})


class Test강제_채널:
    def test_strict_면_완화를_안_준다(self) -> None:
        요구 = ExecutionPolicy().requirements_for(
            config=채널(tool_enforcement=TOOL_ENFORCEMENT_STRICT), tools=ToolSelection.allow(["Read"])
        )
        assert 요구.tool_restriction is ToolRestriction.EXACT_ALLOWLIST
        assert 요구.downgradable_axes == frozenset()


class Test도구_목록이_비면_요구가_없다:
    def test_빈_목록에는_강제할_경계가_없다(self) -> None:
        요구 = ExecutionPolicy().requirements_for(config=None, tools=ToolSelection.unrestricted())
        assert 요구.tool_restriction is None
        assert 요구.downgradable_axes == frozenset()

    def test_strict_채널이어도_빈_목록은_요구가_없다(self) -> None:
        요구 = ExecutionPolicy().requirements_for(
            config=채널(tool_enforcement=TOOL_ENFORCEMENT_STRICT), tools=ToolSelection.unrestricted()
        )
        assert 요구.tool_restriction is None


class Test정책_이름을_남긴다:
    def test_감사_완화는_audited_로_남는다(self) -> None:
        요구 = ExecutionPolicy().requirements_for(config=None, tools=ToolSelection.allow(["Read"]))
        assert 요구.policy == TOOL_ENFORCEMENT_AUDITED

    def test_강제_채널은_strict_로_남는다(self) -> None:
        요구 = ExecutionPolicy().requirements_for(
            config=채널(tool_enforcement=TOOL_ENFORCEMENT_STRICT), tools=ToolSelection.allow(["Read"])
        )
        assert 요구.policy == TOOL_ENFORCEMENT_STRICT

    def test_도구가_없어_요구를_안_세운_것도_이름이_있다(self) -> None:
        요구 = ExecutionPolicy().requirements_for(config=None, tools=ToolSelection.unrestricted())
        assert 요구.policy == NO_TOOLS_POLICY

    def test_아무도_안_세운_요구는_이름이_비어_있다(self) -> None:
        from slack_cli_agent.engine.capability import ExecutionRequirements

        assert ExecutionRequirements().policy == ""


class Test설정값_검증:
    @pytest.mark.parametrize("값", ["strinct", "", None, False, 0, ["strict"]])
    def test_키가_있는데_값이_잘못되면_막는다(self, 값: object) -> None:
        with pytest.raises(ConfigError):
            ChannelConfig.from_dict("C1", {"tool_enforcement": 값})

    def test_설정이_없으면_기본은_audited_다(self) -> None:
        assert ChannelConfig.from_dict("C1", {}).tool_enforcement == TOOL_ENFORCEMENT_AUDITED
