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


class TestProtocolCompliance:
    def test_engine_caller_satisfies_protocol(self) -> None:
        # EngineCaller is not @runtime_checkable, so isinstance cannot be used. Check structurally that run()
        # exists with the Protocol signature (prompt, session_id, resume) and plugs into the slot ReviewTask expects.
        caller, _ = make_caller()
        params = list(inspect.signature(caller.run).parameters)
        protocol_params = list(inspect.signature(EngineCaller.run).parameters)[1:]
        assert params == protocol_params
        response = caller.run("프롬프트", "세션1", False)
        assert isinstance(response, EngineResponse)


class TestEngineRequestAssembly:
    def test_passed_argument_value_is_forwarded_as_is(self) -> None:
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

    def test_an_execution_assurance_requirement_is_attached_to_a_request_given_tools(self) -> None:
        caller, invoker = make_caller()
        caller.run("프롬프트", None, False)
        requirement = invoker.calls[0].requirements
        assert requirement.tool_restriction is ToolRestriction.EXACT_ALLOWLIST
        assert requirement.downgradable_axes == frozenset({"tool_restriction"})

    def test_no_tool_means_no_requirement(self) -> None:
        caller, invoker = make_caller(tools=None)
        caller.run("프롬프트", None, False)
        assert invoker.calls[0].requirements.tool_restriction is None

    def test_calling_with_resume_true_makes_engine_request_resume_true_too(self) -> None:
        caller, invoker = make_caller()
        caller.run("프롬프트", "세션1", True)
        request = invoker.calls[0]
        assert request.resume is True

    def test_trust_level_is_pinned_to_owner(self) -> None:
        caller, invoker = make_caller()
        caller.run("프롬프트", "세션1", False)
        request = invoker.calls[0]
        assert request.trust_level is TrustLevel.OWNER

    def test_it_runs_with_the_injected_invoker(self) -> None:
        profile = make_profile()
        engine = FakeEngine(profile, RuntimeSettings())
        invoker = DirectInvoker(EngineRunner(RuntimeSettings()), engine)
        caller, _ = make_caller(profile=profile, invoker=invoker)
        assert caller._invoker is invoker

    def test_does_not_take_executor_directly(self) -> None:
        params = set(inspect.signature(ReviewEngineCaller.__init__).parameters)
        assert "runner" not in params
        assert "engine" not in params
        assert "invoker" in params


class TestDefaults:
    def test_without_model_uses_default_model_and_owner_effort_lower_bound(self) -> None:
        profile = make_profile()
        caller, invoker = make_caller(profile=profile)
        caller.run("프롬프트", "세션1", False)
        request = invoker.calls[0]
        assert request.model == profile.primary_engine.model
        assert request.effort == OWNER_EFFORT_MIN

    def test_model_and_effort_given_to_the_constructor_are_used(self) -> None:
        caller, invoker = make_caller(model="opus-custom", effort="max")
        caller.run("프롬프트", "세션1", False)
        request = invoker.calls[0]
        assert request.model == "opus-custom"
        assert request.effort == "max"

    def test_readable_dirs_and_allowed_tools_default_to_empty_tuples(self) -> None:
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


class TestFailureResponse:
    def test_engine_failure_raises_no_exception_and_returns_response_as_is(self) -> None:
        failure = _response(ok=False, body="한도 초과")
        caller, _ = make_caller(invoker=FakeInvoker(failure))
        response = caller.run("프롬프트", "세션1", False)
        assert response.ok is False
        assert response.body == "한도 초과"
        assert response is failure


class TestProgressLogDelivery:
    def test_the_received_path_goes_into_the_request(self) -> None:
        caller, invoker = make_caller()
        caller.run("프롬프트", "세션1", False, Path("/tmp/진행.log"))
        assert invoker.calls[0].progress_log == Path("/tmp/진행.log")

    def test_omitted_has_no_progress_log(self) -> None:
        caller, invoker = make_caller()
        caller.run("프롬프트", "세션1", False)
        assert invoker.calls[0].progress_log is None


class TestRequestCorrelationKey:
    """One review calls the engine twice (main run and split retry); the same key makes it count as one review."""

    def test_the_received_key_goes_into_the_request(self) -> None:
        caller, invoker = make_caller()
        caller.run("프롬프트", "세션1", False, request_id="review-C1-1.1")
        assert invoker.calls[0].request_id == "review-C1-1.1"

    def test_omitted_is_blank_value(self) -> None:
        caller, invoker = make_caller()
        caller.run("프롬프트", "세션1", False)
        assert invoker.calls[0].request_id == ""


class TestRequestModelReachesCallerFromRunner:
    """Testing adapter, runner and record separately with doubles passes even if the links break.
    Here the real runner is used to check the requested model reaches the response."""

    def test_request_model_comes_back_in_response(self, tmp_path: Path) -> None:
        from test_engine import FakeCompleted, pass_policy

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
            environment_policy=pass_policy(),
        )
        caller, _ = make_caller(
            invoker=DirectInvoker(runner, engine), workdir=tmp_path, model="opus"
        )

        response = caller.run("프롬프트", None, False)

        assert response.failure_reason is None
        assert response.model_asked == "opus"


class TestRequester:
    @staticmethod
    def _trust() -> Principal:
        return Principal(user_id="U2", channel="C1", trust=TrustLevel.TRUSTED, is_direct_message=False)

    def test_non_owner_runs_with_tools_and_guidelines_given_by_scope_function(self) -> None:
        received: list[tuple[Principal, str]] = []

        def scope(requester: Principal, prompt: str) -> tuple[ToolSelection, str]:
            received.append((requester, prompt))
            return ToolSelection.allow(["Read"]), "비소유자 지침"

        caller, invoker = make_caller(tools=None, scoped=scope)
        caller.run("프롬프트", None, False, requester=self._trust())
        request = invoker.calls[0]
        assert received == [(self._trust(), "프롬프트")]
        assert request.trust_level is TrustLevel.TRUSTED
        assert request.tools.names == ("Read",)
        assert request.system_prompt == "비소유자 지침"
        assert request.requirements.tool_restriction is ToolRestriction.EXACT_ALLOWLIST

    def test_without_a_scope_function_the_non_owner_check_does_not_run(self) -> None:
        import pytest

        caller, invoker = make_caller(tools=None)
        with pytest.raises(RuntimeError):
            caller.run("프롬프트", None, False, requester=self._trust())
        assert invoker.calls == []

    def test_the_grade_is_set_by_the_actual_requester_and_the_received_tools(self) -> None:
        received: list[tuple[Principal | None, tuple[str, ...]]] = []

        def grade(requester: Principal | None, tools: ToolSelection) -> str:
            received.append((requester, tools.names))
            return "readonly" if requester else "owner_trusted"

        def scope(requester: Principal, prompt: str) -> tuple[ToolSelection, str]:
            return ToolSelection.allow(["Read"]), "비소유자 지침"

        caller, invoker = make_caller(tools=None, scoped=scope, turn_tier=grade)
        caller.run("프롬프트", None, False, requester=self._trust())
        caller.run("프롬프트", None, False)
        assert [c.turn_tier for c in invoker.calls] == ["readonly", "owner_trusted"]
        assert received[0] == (self._trust(), ("Read",))
        assert received[1][0] is None

    def test_owner_requester_uses_existing_assembly(self) -> None:
        caller, invoker = make_caller(tools=None)
        owner = Principal(user_id="U1", channel="C1", trust=TrustLevel.OWNER, is_direct_message=False)
        caller.run("프롬프트", None, False, requester=owner)
        assert invoker.calls[0].trust_level is TrustLevel.OWNER
        assert invoker.calls[0].tools.access is ToolAccess.UNRESTRICTED
