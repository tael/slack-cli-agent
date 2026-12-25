from __future__ import annotations

from typing import Any

from pipeline_builders import (
    FakeComposer,
    FakeEngine,
    _tool_policy,
    build_pipeline,
    fail_response,
    make_ctx,
    ok_response,
)

from slack_cli_agent.auth.policy import turn_tier
from slack_cli_agent.auth.principal import Principal, TrustLevel, TurnTier
from slack_cli_agent.config.channel import ChannelConfig
from slack_cli_agent.engine.capability import EngineCapabilities, ExecutionIsolation
from slack_cli_agent.engine.tool_selection import ToolSelection
from slack_cli_agent.prompt.sections import TIER_NOTES, CompositionContext, TurnTierSection


def _principal(user: str = "U1", trust: TrustLevel = TrustLevel.GENERAL) -> Principal:
    return Principal(user_id=user, channel="C1", trust=trust, is_direct_message=False)


def _channel(**fields: object) -> ChannelConfig:
    return ChannelConfig(channel_id="C1", name="테스트", **fields)  # type: ignore[arg-type]


class TestGradeVerdict:
    def test_grades_are_the_same_nine_as_examplebot(self) -> None:
        assert {t.value for t in TurnTier} == {
            "readonly", "owner_trusted", "owner", "delegated", "bot",
            "operator_full", "operator", "airflow", "read",
        }

    def test_a_read_only_flow_is_readonly_whoever_calls_it(self) -> None:
        owner = _principal("UOWNER", TrustLevel.OWNER)
        assert turn_tier(owner, None, full_authority=True, readonly=True) is TurnTier.READONLY

    def test_owner_is_owner_trusted_in_full_authority_slot(self) -> None:
        owner = _principal("UOWNER", TrustLevel.OWNER)
        assert turn_tier(owner, None, full_authority=True) is TurnTier.OWNER_TRUSTED
        assert turn_tier(owner, None, full_authority=False) is TurnTier.OWNER

    def test_delegation_is_delegated_even_if_bot(self) -> None:
        assert turn_tier(_principal(), None, full_authority=False, is_bot=True,
                         delegated=True) is TurnTier.DELEGATED

    def test_bot_in_operators_is_still_bot(self) -> None:
        config = _channel(operators=frozenset({"*"}))
        assert turn_tier(_principal(), config, full_authority=False, is_bot=True) is TurnTier.BOT

    def test_operators_splits_by_whether_operator_full(self) -> None:
        assert turn_tier(_principal(), _channel(operators=frozenset({"U1"})),
                         full_authority=False) is TurnTier.OPERATOR
        assert turn_tier(_principal(), _channel(operators=frozenset({"*"}), operator_full=True),
                         full_authority=False) is TurnTier.OPERATOR_FULL

    def test_airflow_admins_is_airflow(self) -> None:
        config = _channel(airflow_admins=frozenset({"U1"}))
        assert turn_tier(_principal(), config, full_authority=False) is TurnTier.AIRFLOW

    def test_other_non_owner_is_read(self) -> None:
        assert turn_tier(_principal(), _channel(), full_authority=False) is TurnTier.READ
        assert turn_tier(_principal(), None, full_authority=False) is TurnTier.READ


class TestGradeNoticeSection:
    def _ctx(self, tier: str) -> CompositionContext:
        return CompositionContext(principal=_principal(), turn_tier=tier)

    def test_every_grade_has_a_notice_phrase(self) -> None:
        assert set(TIER_NOTES) == set(TurnTier)

    def test_a_read_only_turn_says_not_to_write_that_there_is_no_means(self) -> None:
        section = TurnTierSection()
        ctx = CompositionContext(principal=_principal(), turn_tier="read", turn_reads_only=True)
        assert section.applies_to(ctx)
        text = section.render(ctx)
        assert text.startswith("[이 턴 권한 : 비소유자 턴. 이 턴은 조회만 한다")
        assert "'수단이 없다'고 답하지 않는다" in text
        assert "'이 턴 권한 밖'" in text

    def test_does_not_announce_if_the_grade_is_unknown(self) -> None:
        assert not TurnTierSection().applies_to(self._ctx(""))


class TestPipeline:
    def test_non_owner_turn_leaves_read_grade_in_guidelines_and_audit_row(self) -> None:
        composer = FakeComposer()
        pipeline, parts = build_pipeline(responses=[ok_response()], composer=composer)

        pipeline.handle(make_ctx(user="U1"))

        assert composer.contexts[0].turn_tier == "read"
        assert parts["audit"].records[0]["tier"] == "read"

    def test_non_owner_in_operators_channel_is_operator_grade(self) -> None:
        composer = FakeComposer()
        pipeline, parts = build_pipeline(
            responses=[ok_response()], composer=composer,
            channels={"C1": _channel(operators=frozenset({"U1"}))},
        )

        pipeline.handle(make_ctx(user="U1"))

        assert composer.contexts[0].turn_tier == "operator"
        assert parts["audit"].records[0]["tier"] == "operator"

    def test_owner_dm_is_owner_trusted(self) -> None:
        pipeline, parts = build_pipeline(responses=[ok_response()])

        pipeline.handle(make_ctx(user="UOWNER", channel="D1", thread_ts="1700000001.000100"))

        assert parts["audit"].records[0]["tier"] == "owner_trusted"


def _render(**fields: Any) -> str:
    ctx = CompositionContext(principal=_principal(), **fields)
    return TurnTierSection().render(ctx)


class TestNoticeGivenWithActualTools:
    def test_a_lookup_only_turn_writes_execution_as_outside_permission(self) -> None:
        text = _render(turn_tier="operator_full", turn_reads_only=True)
        assert "이 턴은 조회만 한다" in text
        assert "제한 없는 셸" not in text

    def test_no_airflow_control_promised_without_airflow_wrapper(self) -> None:
        text = _render(turn_tier="airflow", turn_reads_only=True)
        assert "Airflow 제어" not in text

    def test_read_turn_given_a_scope_grant_records_that_tool(self) -> None:
        text = _render(turn_tier="read", turn_acting_tools=("Bash(ops_ctl.sh:*)",))
        assert "Bash(ops_ctl.sh:*)" in text
        assert "실행 도구는 없다" not in text

    def test_shortens_listing_when_many_execution_tools(self) -> None:
        names = tuple(f"mcp__x__t{i}" for i in range(10))
        text = _render(turn_tier="owner", turn_acting_tools=names)
        assert "mcp__x__t7" in text and "mcp__x__t8" not in text
        assert "외 2개" in text


class TestPipelinePath:
    def test_new_session_retry_also_announces_grade(self) -> None:
        composer = FakeComposer()
        pipeline, parts = build_pipeline(
            responses=[fail_response("nonzero_exit"), ok_response()], composer=composer,
        )

        pipeline.handle(make_ctx(user="U1"))

        assert len(parts["runner"].calls) == 2
        assert [c.turn_tier for c in composer.contexts] == ["read", "read"]
        assert parts["runner"].calls[1].turn_tier == "read"
        assert parts["audit"].records[0]["tier"] == "read"

    def test_a_non_owner_given_a_scope_grant_has_that_tool_disclosed(self) -> None:
        composer = FakeComposer()
        pipeline, _ = build_pipeline(
            responses=[ok_response()], composer=composer,
            tool_policy=_tool_policy(("Read", "Bash(ops_ctl.sh:*)")),
        )

        pipeline.handle(make_ctx(user="U1"))

        assert composer.contexts[0].turn_reads_only is False
        assert composer.contexts[0].turn_acting_tools == ("Bash(ops_ctl.sh:*)",)

    def test_read_only_sandbox_engine_announces_operator_turn_as_lookup_only_too(self, monkeypatch) -> None:
        monkeypatch.setattr(
            FakeEngine, "capabilities_for",
            lambda self, request: EngineCapabilities(
                execution_isolation=ExecutionIsolation.READONLY_SANDBOX,
            ),
        )
        composer = FakeComposer()
        pipeline, _ = build_pipeline(
            responses=[ok_response()], composer=composer,
            channels={"C1": _channel(operators=frozenset({"U1"}), operator_full=True)},
            tool_policy=_tool_policy(("Read", "Bash", "Edit")),
        )

        pipeline.handle(make_ctx(user="U1"))

        assert composer.contexts[0].turn_tier == "operator_full"
        assert composer.contexts[0].turn_reads_only is True
        assert composer.contexts[0].turn_acting_tools == ()


class TestWatchAndReview:
    def _app(self, tmp_path, monkeypatch):
        from test_application import FakeSlackClient, _prompt_assembly_stub, write_profile

        from slack_cli_agent.core.application import Application
        from slack_cli_agent.engine.runner import EngineRunner

        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        composer = _prompt_assembly_stub()
        app._composer = lambda: composer  # type: ignore[method-assign]
        sent: list[Any] = []
        monkeypatch.setattr(EngineRunner, "run", lambda self, engine, request: sent.append(request))
        return app, composer, sent

    def test_watch_check_turn_announces_readonly_grade_and_keeps_it_in_request(self, tmp_path, monkeypatch) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJob
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        app, composer, sent = self._app(tmp_path, monkeypatch)
        app._watch_run_check(WatchJob(
            id=1, channel="C1", thread_ts="1.1", condition="배포 확인",
            created_at=0.0, last_run=None, trust=TrustLevel.GENERAL,
        ), WatchOutcome.UNKNOWN)

        assert composer.received_context[0].turn_tier == "readonly"
        assert composer.received_context[0].turn_reads_only is True
        assert sent[0].turn_tier == "readonly"

    def test_a_review_turn_discloses_the_owner_grade_and_leaves_it_on_the_request(self, tmp_path, monkeypatch) -> None:
        app, composer, sent = self._app(tmp_path, monkeypatch)
        caller = app._review_engine(postmortem=True)

        caller.run("부검 대상", None, False)

        assert composer.received_context[0].turn_tier in {"owner", "owner_trusted"}
        assert sent[0].turn_tier == composer.received_context[0].turn_tier


class TestGuaranteeRecord:
    def test_the_assurance_record_keeps_the_grade(self) -> None:
        from pathlib import Path

        from slack_cli_agent.engine.base import EngineRequest
        from slack_cli_agent.engine.runner import EngineRunner

        records: list[dict[str, Any]] = []

        class _Audit:
            def record(self, kind: str, **fields: Any) -> None:
                records.append(fields)

        runner = EngineRunner.__new__(EngineRunner)
        runner._audit = _Audit()  # type: ignore[attr-defined]
        request = EngineRequest(
            prompt="p", system_prompt="", session_id=None, resume=False, model=None,
            effort="", workdir=Path("/tmp"), turn_tier="readonly",
        )
        runner._record_capabilities(FakeEngine(), request, EngineCapabilities())

        assert records[0]["tier"] == "readonly"


class TestFallbackEngine:
    _ACTING = ToolSelection.allow(["Read", "Bash"])

    def _fallback(self, tmp_path):
        from engine_support import named
        from test_engine import SETTINGS, FakeCompleted, RecordingEngine, codex_profile, pass_policy

        from slack_cli_agent.engine.runner import EngineRunner, FallbackEngine
        from slack_cli_agent.engine.switcher import EngineSwitcher

        profile = codex_profile(tmp_path)
        primary = named(RecordingEngine, "claude")(profile, SETTINGS)
        secondary = named(RecordingEngine, "codex")(profile, SETTINGS)
        # Claude as the primary holds Bash on a non-owner operator turn, while codex as the secondary runs read-only.
        primary.capabilities_for = lambda request: EngineCapabilities(  # type: ignore[method-assign]
            execution_isolation=ExecutionIsolation.NONE,
        )
        secondary.capabilities_for = lambda request: EngineCapabilities(  # type: ignore[method-assign]
            execution_isolation=ExecutionIsolation.READONLY_SANDBOX,
        )
        switcher = EngineSwitcher(tmp_path / "engine_state.json")
        runner = EngineRunner(
            SETTINGS,
            subprocess_runner=lambda cmd, cwd, timeout, env=None: FakeCompleted(stdout="", returncode=0),
            environment_policy=pass_policy(),
        )
        return FallbackEngine(primary, secondary, switcher, runner), primary, secondary, switcher

    def _request(self, engine) -> Any:
        from pathlib import Path

        from slack_cli_agent.core.pipeline import tier_note_retarget, turn_reach
        from slack_cli_agent.engine.base import EngineRequest

        principal = _principal()
        base = EngineRequest(
            prompt="p", system_prompt="", session_id=None, resume=False, model=None,
            effort="", workdir=Path("/tmp"), tools=self._ACTING, turn_tier="operator",
        )
        reach = turn_reach(engine, base)
        note = _render(turn_tier="operator", turn_reads_only=reach[0], turn_acting_tools=reach[1])
        from dataclasses import replace
        return replace(base, system_prompt=f"앞 지침\n{note}\n뒤 지침",
                       retarget=tier_note_retarget(principal, "operator"))

    def test_the_grade_remains_in_the_assurance_record_of_an_alternate_engine_turn(self, tmp_path) -> None:
        fallback, _primary, secondary, switcher = self._fallback(tmp_path)
        switcher.begin_switch("weekly limit", engine_name="codex")
        switcher.approve()

        fallback._run_secondary(self._request(fallback))

        assert secondary.built[0].turn_tier == "operator"

    def test_in_switched_state_the_pre_execution_reach_check_uses_the_substitute_engine(self, tmp_path) -> None:
        from slack_cli_agent.core.pipeline import turn_reach

        fallback, _primary, _secondary, switcher = self._fallback(tmp_path)
        switcher.begin_switch("weekly limit", engine_name="codex")
        switcher.approve()

        # A freshly started process, so _active is the primary; the engine to run is the secondary.
        assert turn_reach(fallback, self._request(fallback)) == (True, ())

    def test_switching_to_substitute_engine_within_turn_gets_lookup_only_sentence(self, tmp_path) -> None:
        fallback, _primary, secondary, _switcher = self._fallback(tmp_path)
        request = self._request(fallback)
        assert "Bash" in request.system_prompt

        fallback._run_secondary(request)

        sent = secondary.built[0].system_prompt
        assert "이 턴은 조회만 한다" in sent
        assert "실행 도구는 Bash" not in sent
        assert sent.startswith("앞 지침\n") and sent.endswith("\n뒤 지침")

    def test_a_note_in_the_user_prompt_header_is_retargeted_too(self, tmp_path) -> None:
        from dataclasses import replace

        fallback, _primary, secondary, _switcher = self._fallback(tmp_path)
        request = self._request(fallback)
        request = replace(request, prompt=request.system_prompt, system_prompt="")

        fallback._run_secondary(request)

        sent = secondary.built[0].prompt
        assert "이 턴은 조회만 한다" in sent and "실행 도구는 Bash" not in sent

    def test_recovery_probe_receives_first_attempt_baseline_sentence(self, tmp_path) -> None:
        fallback, primary, _secondary, switcher = self._fallback(tmp_path)
        switcher.begin_switch("weekly limit", engine_name="codex")
        switcher.approve()
        request = self._request(fallback)
        assert "이 턴은 조회만 한다" in request.system_prompt

        fallback._probe_primary_recovery(request)

        sent = primary.built[0].system_prompt
        assert "이 턴에 붙은 실행 도구는 Bash 이다" in sent
        assert "이 턴은 조회만 한다" not in sent


class TestDelegationTurnNotice:
    def test_delegation_turn_says_only_agent_is_direct_and_workers_use_tools(self) -> None:
        text = _render(
            turn_tier="owner", delegation=True, turn_acting_tools=("Write", "Edit", "Bash"),
        )
        assert text.startswith(
            "[이 턴 권한 : 소유자 턴. 메인은 Agent 만 부른다. "
            "아래 도구는 작업자가 쓰는 도구다: Write, Edit, Bash."
        )
        assert "이 턴에 붙은 실행 도구" not in text
        assert "Write, Edit, Bash" in text
        assert "메인은 맞는 작업자에게 Agent 로 맡긴다" in text
        assert "그 밖의 실행은 이 턴 권한 밖이다" in text
        assert "작업자에게 조회를 맡겨 답한다" in text
        assert text.count("메인은 Agent 만 부른다") == 1
        assert "붙은 조회 도구로 먼저 찾아" not in text
        assert "'수단이 없다'고 답하지 않는다" in text

    def test_delegation_turn_without_named_tools_still_hands_off(self) -> None:
        text = _render(turn_tier="owner_trusted", delegation=True)
        assert "메인은 Agent 만 부른다" in text
        assert "이 턴에 붙은 실행 도구" not in text

    def test_delegation_read_only_turn_keeps_write_outside_permission(self) -> None:
        text = _render(turn_tier="read", delegation=True, turn_reads_only=True)
        assert "메인은 Agent 만 부른다" in text
        assert "파일 쓰기, 쓰기 명령, 외부 쓰기는 이 턴 권한 밖이다" in text

    def test_non_delegation_turn_keeps_original_wording(self) -> None:
        text = _render(turn_tier="owner", turn_acting_tools=("Write", "Edit"))
        assert text == (
            "[이 턴 권한 : 소유자 턴. 이 턴에 붙은 실행 도구는 Write, Edit 이다. "
            "그 밖의 실행은 이 턴 권한 밖이다. "
            "권한 밖인 수단은 '이 턴 권한 밖'이라고 답한다. '수단이 없다'고 답하지 않는다. "
            "조회로 답할 수 있는 질문은 붙은 조회 도구로 먼저 찾아 답한다]"
        )
        assert "Agent 만 부른다" not in text

    def test_chat_delegation_turn_drops_lookup_line(self) -> None:
        text = _render(turn_tier="owner", delegation=True, channel_mode="chat")
        assert "조회를 맡겨 답한다" not in text

    def test_retarget_keeps_delegation_wording(self) -> None:
        from slack_cli_agent.core.pipeline import tier_note_retarget

        assert tier_note_retarget(_principal(), "owner", True) is not None
