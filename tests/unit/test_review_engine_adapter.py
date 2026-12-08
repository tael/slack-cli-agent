from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

from slack_cli_agent.auth.policy import OWNER_EFFORT_MIN
from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.base import (
    CallOrigin,
    Engine,
    EngineRequest,
    EngineResponse,
    UsageLimit,
)
from slack_cli_agent.engine.capability import (
    EngineCapabilities,
    ExecutionIsolation,
    InstructionBoundary,
    ToolRestriction,
)
from slack_cli_agent.engine.runner import DirectInvoker, EngineInvoker, EngineRunner
from slack_cli_agent.engine.tool_selection import ToolAccess, ToolSelection
from slack_cli_agent.review.base import EngineCaller
from slack_cli_agent.review.engine_adapter import ReviewEngineCaller


def make_profile(**overrides) -> Profile:
    data: dict[str, Any] = {
        "name": "테스트봇",
        "primary_engine": {
            "type": "claude",
            "binary": "/usr/bin/true",
            "model": "sonnet",
            "model_owner": "opus",
        },
        "owner_user_id": "U1",
        "troubleshoot_channel": "TS",
    }
    data.update(overrides)
    return Profile.from_dict(data)


class FakeEngine(Engine):

    name = "fake"

    def build_command(self, request: EngineRequest) -> list[str]:
        raise NotImplementedError

    def parse(self, stdout: str, stderr: str, returncode: int) -> EngineResponse:
        raise NotImplementedError

    def new_session_id(self) -> str:
        return "engine-session"

    def detect_usage_limit(self, response: EngineResponse) -> UsageLimit | None:
        return None


class FakeInvoker(EngineInvoker):

    def __init__(self, response: EngineResponse) -> None:
        self._response = response
        self.calls: list[EngineRequest] = []
        self.origins: list[CallOrigin] = []

    def invoke(self, request: EngineRequest,
               origin: CallOrigin = CallOrigin.INTERACTIVE) -> EngineResponse:
        self.calls.append(request)
        self.origins.append(origin)
        return self._response


def _response(ok: bool = True, body: str = "결과") -> EngineResponse:
    return EngineResponse(
        ok=ok, body=body, session_id="s1" if ok else None, model_actual=None,
        elapsed=1.0, turns=1 if ok else None, usage=None,
        failure_reason=None if ok else "nonzero_exit",
    )


def make_caller(**overrides) -> tuple[ReviewEngineCaller, FakeInvoker]:
    profile = overrides.pop("profile", None) or make_profile()
    invoker = overrides.pop("invoker", None) or FakeInvoker(_response())
    kwargs: dict[str, Any] = {
        "invoker": invoker,
        "profile": profile,
        "workdir": Path("/code"),
        "system_prompt": "시스템 프롬프트",
        "readable_dirs": (Path("/persona"),),
        "tools": ToolSelection.allow(["Read"]),
    }
    kwargs.update(overrides)
    return ReviewEngineCaller(**kwargs), invoker


class TestProtocol준수:
    def test_EngineCaller_Protocol을만족한다(self) -> None:
        # EngineCaller is not @runtime_checkable, so isinstance cannot be used. Check structurally that run()
        # exists with the Protocol signature (prompt, session_id, resume) and plugs into the slot ReviewTask expects.
        caller, _ = make_caller()
        params = list(inspect.signature(caller.run).parameters)
        protocol_params = list(inspect.signature(EngineCaller.run).parameters)[1:]
        assert params == protocol_params
        response = caller.run("프롬프트", "세션1", False)
        assert isinstance(response, EngineResponse)


class TestEngineRequest조립:
    def test_인자로받은값이그대로전달된다(self) -> None:
        caller, invoker = make_caller()
        caller.run("프롬프트", "세션1", False)
        assert len(invoker.calls) == 1
        request = invoker.calls[0]
        assert request.prompt == "프롬프트"
        assert request.session_id == "세션1"
        assert request.resume is False
        assert request.system_prompt == "시스템 프롬프트"
        assert request.workdir == Path("/code")
        assert request.readable_dirs == (Path("/persona"),)
        assert request.tools.names == ("Read",)

    def test_도구를_준_요청에는_실행_보장_요구가_붙는다(self) -> None:
        caller, invoker = make_caller()
        caller.run("프롬프트", None, False)
        요구 = invoker.calls[0].requirements
        assert 요구.tool_restriction is ToolRestriction.EXACT_ALLOWLIST
        assert 요구.downgradable_axes == frozenset({"tool_restriction"})

    def test_도구가_없으면_요구도_없다(self) -> None:
        caller, invoker = make_caller(tools=None)
        caller.run("프롬프트", None, False)
        assert invoker.calls[0].requirements.tool_restriction is None

    def test_resume_True로부르면_EngineRequest_resume도_True다(self) -> None:
        caller, invoker = make_caller()
        caller.run("프롬프트", "세션1", True)
        request = invoker.calls[0]
        assert request.resume is True

    def test_trust_level은_OWNER로_고정된다(self) -> None:
        caller, invoker = make_caller()
        caller.run("프롬프트", "세션1", False)
        request = invoker.calls[0]
        assert request.trust_level is TrustLevel.OWNER

    def test_주입받은_invoker로_실행한다(self) -> None:
        profile = make_profile()
        engine = FakeEngine(profile, RuntimeSettings())
        invoker = DirectInvoker(EngineRunner(RuntimeSettings()), engine)
        caller, _ = make_caller(profile=profile, invoker=invoker)
        assert caller._invoker is invoker

    def test_실행기를_직접_받지_않는다(self) -> None:
        params = set(inspect.signature(ReviewEngineCaller.__init__).parameters)
        assert "runner" not in params
        assert "engine" not in params
        assert "invoker" in params


class Test기본값:
    def test_model을안주면기본모델과소유자effort하한을쓴다(self) -> None:
        profile = make_profile()
        caller, invoker = make_caller(profile=profile)
        caller.run("프롬프트", "세션1", False)
        request = invoker.calls[0]
        assert request.model == profile.primary_engine.model
        assert request.effort == OWNER_EFFORT_MIN

    def test_model과effort를생성자에서받으면그값을쓴다(self) -> None:
        caller, invoker = make_caller(model="opus-custom", effort="max")
        caller.run("프롬프트", "세션1", False)
        request = invoker.calls[0]
        assert request.model == "opus-custom"
        assert request.effort == "max"

    def test_readable_dirs와allowed_tools기본값은빈튜플이다(self) -> None:
        profile = make_profile()
        invoker = FakeInvoker(_response())
        caller = ReviewEngineCaller(
            invoker=invoker,
            profile=profile,
            workdir=Path("/code"),
            system_prompt="프롬프트",
        )
        caller.run("프롬프트", "세션1", False)
        request = invoker.calls[0]
        assert request.readable_dirs == ()
        assert request.tools.access is ToolAccess.UNRESTRICTED


class Test실패응답:
    def test_엔진이실패해도예외를내지않고응답을그대로돌려준다(self) -> None:
        failure = _response(ok=False, body="한도 초과")
        caller, _ = make_caller(invoker=FakeInvoker(failure))
        response = caller.run("프롬프트", "세션1", False)
        assert response.ok is False
        assert response.body == "한도 초과"
        assert response is failure


class Test진행_로그_전달:
    def test_받은_경로를_요청에_넣는다(self) -> None:
        caller, invoker = make_caller()
        caller.run("프롬프트", "세션1", False, Path("/tmp/진행.log"))
        assert invoker.calls[0].progress_log == Path("/tmp/진행.log")

    def test_안_주면_진행_로그가_없다(self) -> None:
        caller, invoker = make_caller()
        caller.run("프롬프트", "세션1", False)
        assert invoker.calls[0].progress_log is None


class Test요청_상관관계_키:
    """One review calls the engine twice (main run and split retry); the same key makes it count as one review."""

    def test_받은_키를_요청에_넣는다(self) -> None:
        caller, invoker = make_caller()
        caller.run("프롬프트", "세션1", False, request_id="review-C1-1.1")
        assert invoker.calls[0].request_id == "review-C1-1.1"

    def test_안_주면_빈_값이다(self) -> None:
        caller, invoker = make_caller()
        caller.run("프롬프트", "세션1", False)
        assert invoker.calls[0].request_id == ""


class Test요청_모델이_실행기에서_호출자까지_온다:
    """Testing adapter, runner and record separately with doubles passes even if the links break.
    Here the real runner is used to check the requested model reaches the response."""

    def test_요청_모델이_응답에_실려_온다(self, tmp_path: Path) -> None:
        from test_engine import FakeCompleted, 통과정책

        engine = FakeEngine(make_profile(), RuntimeSettings())
        engine.capabilities_for = lambda request: EngineCapabilities(  # type: ignore[method-assign]
            tool_restriction=ToolRestriction.EXACT_ALLOWLIST,
            execution_isolation=ExecutionIsolation.READONLY_SANDBOX,
            instruction_boundary=InstructionBoundary.NATIVE,
        )
        engine.parse = lambda stdout, stderr, returncode: _response()  # type: ignore[method-assign]
        engine.build_command = lambda request: ["/usr/bin/true"]  # type: ignore[method-assign]
        runner = EngineRunner(
            RuntimeSettings(),
            subprocess_runner=lambda cmd, cwd, timeout, env=None: FakeCompleted(stdout="", returncode=0),
            environment_policy=통과정책(),
        )
        caller, _ = make_caller(
            invoker=DirectInvoker(runner, engine), workdir=tmp_path, model="opus"
        )

        response = caller.run("프롬프트", None, False)

        assert response.failure_reason is None
        assert response.model_asked == "opus"


class Test요청자:
    @staticmethod
    def _신뢰() -> Principal:
        return Principal(user_id="U2", channel="C1", trust=TrustLevel.TRUSTED, is_direct_message=False)

    def test_비소유자는_범위_함수가_준_도구와_지침으로_돈다(self) -> None:
        받은: list[tuple[Principal, str]] = []

        def 범위(requester: Principal, prompt: str) -> tuple[ToolSelection, str]:
            받은.append((requester, prompt))
            return ToolSelection.allow(["Read"]), "비소유자 지침"

        caller, invoker = make_caller(tools=None, scoped=범위)
        caller.run("프롬프트", None, False, requester=self._신뢰())
        request = invoker.calls[0]
        assert 받은 == [(self._신뢰(), "프롬프트")]
        assert request.trust_level is TrustLevel.TRUSTED
        assert request.tools.names == ("Read",)
        assert request.system_prompt == "비소유자 지침"
        assert request.requirements.tool_restriction is ToolRestriction.EXACT_ALLOWLIST

    def test_범위_함수가_없으면_비소유자_점검을_돌리지_않는다(self) -> None:
        import pytest

        caller, invoker = make_caller(tools=None)
        with pytest.raises(RuntimeError):
            caller.run("프롬프트", None, False, requester=self._신뢰())
        assert invoker.calls == []

    def test_등급은_실제_요청자와_받은_도구로_정한다(self) -> None:
        받은: list[tuple[Principal | None, tuple[str, ...]]] = []

        def 등급(requester: Principal | None, tools: ToolSelection) -> str:
            받은.append((requester, tools.names))
            return "readonly" if requester else "owner_trusted"

        def 범위(requester: Principal, prompt: str) -> tuple[ToolSelection, str]:
            return ToolSelection.allow(["Read"]), "비소유자 지침"

        caller, invoker = make_caller(tools=None, scoped=범위, turn_tier=등급)
        caller.run("프롬프트", None, False, requester=self._신뢰())
        caller.run("프롬프트", None, False)
        assert [c.turn_tier for c in invoker.calls] == ["readonly", "owner_trusted"]
        assert 받은[0] == (self._신뢰(), ("Read",))
        assert 받은[1][0] is None

    def test_소유자_요청자는_기존_조립을_쓴다(self) -> None:
        caller, invoker = make_caller(tools=None)
        owner = Principal(user_id="U1", channel="C1", trust=TrustLevel.OWNER, is_direct_message=False)
        caller.run("프롬프트", None, False, requester=owner)
        assert invoker.calls[0].trust_level is TrustLevel.OWNER
        assert invoker.calls[0].tools.access is ToolAccess.UNRESTRICTED
