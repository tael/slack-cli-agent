"""Learning proposals: analyze channel archives into proposal items through the engine layer."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from engine_support import named
from test_engine import pass_policy

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.base import CallOrigin, Engine, EngineRequest, EngineResponse
from slack_cli_agent.engine.runner import DirectInvoker, EngineInvoker, EngineRunner
from slack_cli_agent.learning.analyzer import ProposalAnalyzer, ProposalBuilder
from slack_cli_agent.learning.progress import FailureKind
from slack_cli_agent.learning.proposal import LearningProposal


class FakeEngine(Engine):
    """Engine that parses a canned stdout instead of running a subprocess."""

    name = "fake"

    def __init__(self, failure_reason: str = "nonzero_exit") -> None:
        # Engine.__init__ requires profile/settings, which this test never uses.
        self.profile = None  # type: ignore[assignment]
        self.settings = None  # type: ignore[assignment]
        self.built_requests: list[EngineRequest] = []
        self._failure_reason = failure_reason

    def build_command(self, request: EngineRequest) -> list[str]:
        self.built_requests.append(request)
        return ["fake"]

    def parse(self, stdout: str, stderr: str, returncode: int) -> EngineResponse:
        if returncode != 0:
            return EngineResponse(
                ok=False, body="실패", session_id=None, model_actual=None,
                elapsed=0.0, turns=None, usage=None, raw={}, failure_reason=self._failure_reason,
            )
        payload = json.loads(stdout)
        return EngineResponse(
            ok=True, body=payload.get("result", ""), session_id=None,
            model_actual=None, elapsed=0.0, turns=None, usage=None, raw=payload,
        )

    def new_session_id(self) -> str:
        return "fixed-session"

    @property
    def spec(self):
        # Engine.spec looks up a profile block and this fake has no profile.
        return SimpleNamespace(model=f"{self.name}-모델")

    def detect_usage_limit(self, response: EngineResponse):
        return None


class record_audit:
    """Audit sink that can accept a downgrade; without one, non-claude engines block the batch."""

    def __init__(self) -> None:
        self.audit_records: list[tuple[str, dict[str, Any]]] = []

    def record(self, kind: str, *, channel: str = "", thread_ts: str = "", **fields: Any) -> None:
        self.audit_records.append((kind, fields))


def make_runner(stdout: str, returncode: int = 0) -> EngineRunner:
    def fake_subprocess(cmd, cwd, timeout, env=None):
        return SimpleNamespace(stdout=stdout, stderr="", returncode=returncode)

    settings = RuntimeSettings(request_timeout_sec=10)
    return EngineRunner(
        settings, subprocess_runner=fake_subprocess, environment_policy=pass_policy(),
        audit=record_audit(),
    )


def analysis_stdout(**fields) -> str:
    data = {"writing_style": [], "channel_facts": [], "corrections": [], "note": ""}
    data.update(fields)
    return json.dumps({"result": json.dumps(data, ensure_ascii=False)})


class TestProposalAnalyzer:
    def test_a_normal_response_is_parsed_as_a_channel_analysis_result(self, tmp_path: Path) -> None:
        engine = FakeEngine()
        runner = make_runner(analysis_stdout(
            channel_facts=["9월 회의는 매주 화요일이다"],
            writing_style=["문장을 짧게 써라"],
        ))
        analyzer = ProposalAnalyzer(
            DirectInvoker(runner, engine), model="m", effort="low", workdir=tmp_path, bot_name="봇",
        )
        outcome = analyzer.analyze_channel("2026-09-14", "공지", "기록 본문", [])
        assert outcome.ok
        result = outcome.result
        assert result is not None
        assert result.channel_facts == ("9월 회의는 매주 화요일이다",)
        assert result.writing_style == ("문장을 짧게 써라",)

    def test_prompt_contains_the_channel_name_and_bot_name(self, tmp_path: Path) -> None:
        engine = FakeEngine()
        runner = make_runner(analysis_stdout())
        analyzer = ProposalAnalyzer(
            DirectInvoker(runner, engine), model="m", effort="low", workdir=tmp_path, bot_name="봇",
        )
        analyzer.analyze_channel("2026-09-14", "공지", "기록 본문", [])
        request = engine.built_requests[0]
        assert "공지" in request.system_prompt
        assert "봇" in request.system_prompt
        assert "기록 본문" in request.prompt

    def _request(self):
        engine = FakeEngine()
        runner = make_runner(analysis_stdout())
        analyzer = ProposalAnalyzer(
            DirectInvoker(runner, engine), model="m", effort="low",
            workdir=Path("/tmp"), bot_name="봇",
        )
        analyzer.analyze_channel("2026-09-14", "공지", "기록 본문", [])
        return engine.built_requests[0]

    def test_gives_no_tools_at_all(self) -> None:
        """An empty tool-name list is not proof: every tool can still be open."""
        from slack_cli_agent.engine.tool_selection import ToolAccess

        assert self._request().tools.access is ToolAccess.FORBIDDEN

    def test_requires_that_prohibition_of_engine(self) -> None:
        """claude enforces it; an engine that cannot is downgraded and the downgrade is audited."""
        from slack_cli_agent.engine.capability import TOOL_AXIS, ToolRestriction

        requirement = self._request().requirements
        assert requirement.tool_restriction is ToolRestriction.ALL_FORBIDDEN
        assert requirement.downgradable_axes == frozenset({TOOL_AXIS})

    def test_engine_execution_failure_is_classified_as_execution_failure(self, tmp_path: Path) -> None:
        engine = FakeEngine()
        runner = make_runner("실패", returncode=1)
        analyzer = ProposalAnalyzer(
            DirectInvoker(runner, engine), model="m", effort="low", workdir=tmp_path, bot_name="봇",
        )
        analysis = analyzer.analyze_channel("2026-09-14", "공지", "기록", [])
        assert analysis.ok is False
        assert analysis.failure is not None
        assert analysis.failure.kind is FailureKind.ENGINE_FAILED
        assert analysis.failure.channel == "공지"

    def test_limit_exhaustion_does_not_lose_its_category(self, tmp_path: Path) -> None:
        """Flattening to a string loses the split between 'unblocks on approval' and plain failure."""
        engine = FakeEngine(failure_reason="usage_limit")
        runner = make_runner("한도", returncode=1)
        analyzer = ProposalAnalyzer(
            DirectInvoker(runner, engine), model="m", effort="low", workdir=tmp_path, bot_name="봇",
        )
        analysis = analyzer.analyze_channel("2026-09-14", "공지", "기록", [])
        assert analysis.failure is not None
        assert analysis.failure.kind is FailureKind.USAGE_LIMIT

    def test_non_json_response_is_split_off_as_reading_failure(self, tmp_path: Path) -> None:
        engine = FakeEngine()
        runner = make_runner(json.dumps({"result": "그냥 문장일 뿐이다"}))
        analyzer = ProposalAnalyzer(
            DirectInvoker(runner, engine), model="m", effort="low", workdir=tmp_path, bot_name="봇",
        )
        analysis = analyzer.analyze_channel("2026-09-14", "공지", "기록", [])
        assert analysis.failure is not None
        assert analysis.failure.kind is FailureKind.DECODE_FAILED


class per_channel_analyzer:
    """Stub that succeeds only for the named channels and fails for the rest."""

    def __init__(self, success: dict[str, str]) -> None:
        self._success = success

    def analyze_channel(self, day, channel_name, archive_text, reactions):
        from slack_cli_agent.learning.analyzer import ChannelAnalysis
        from slack_cli_agent.learning.decoder import ChannelAnalysisResult
        from slack_cli_agent.learning.progress import ChannelFailure, FailureKind

        if channel_name in self._success:
            return ChannelAnalysis.succeeded(ChannelAnalysisResult(channel_facts=("사실 A",)))
        return ChannelAnalysis.failed(
            ChannelFailure(channel=channel_name, kind=FailureKind.ENGINE_FAILED, detail="사유"))


class TestProposalBuilder:
    def test_merges_multiple_channel_results_into_one_proposal(self, tmp_path: Path) -> None:
        engine = FakeEngine()
        runner = make_runner(analysis_stdout(channel_facts=["사실 A"]))
        analyzer = ProposalAnalyzer(
            DirectInvoker(runner, engine), model="m", effort="low", workdir=tmp_path, bot_name="봇",
        )
        builder = ProposalBuilder(analyzer)
        result = builder.build("2026-09-14", {"공지": "기록1", "잡담": "기록2"})
        proposal = LearningProposal.from_results("2026-09-14", result.results)
        assert proposal.day == "2026-09-14"
        assert proposal.channel_knowledge["공지"] == ("사실 A",)
        assert proposal.channel_knowledge["잡담"] == ("사실 A",)

    def test_successful_and_failed_channels_come_out_separately(self, tmp_path: Path) -> None:
        """Merging failures into the note string removes the basis for marking the day complete."""
        analyzer = per_channel_analyzer({"공지": "기록1"})
        result = ProposalBuilder(analyzer).build("2026-09-14", {"공지": "기록1", "잡담": "기록2"})
        assert set(result.results) == {"공지"}
        assert [f.channel for f in result.failures] == ["잡담"]

    def test_ops_failure_is_not_mixed_into_proposal_note(self, tmp_path: Path) -> None:
        analyzer = per_channel_analyzer({})
        result = ProposalBuilder(analyzer).build("2026-09-14", {"잡담": "기록2"})
        proposal = LearningProposal.from_results("2026-09-14", result.results)
        assert proposal.note == ""


class TestAnalyzerUsesDecoder:
    """Building the decoder and the analyzer actually using it are different things."""

    def _analyzer(self, stdout: str, tmp_path: Path) -> ProposalAnalyzer:
        return ProposalAnalyzer(
            DirectInvoker(make_runner(json.dumps({"result": stdout})), FakeEngine()),
            model="m", effort="low", workdir=tmp_path, bot_name="봇",
        )

    def test_proposal_is_read_even_with_explanation_around_it(self, tmp_path: Path) -> None:
        proposal = json.dumps({"writing_style": ["짧게"], "channel_facts": [],
                          "corrections": [], "note": ""}, ensure_ascii=False)
        body = f"분석 결과입니다.\n\n{proposal}\n\n이상입니다."
        outcome = self._analyzer(body, tmp_path).analyze_channel("2026-09-16", "공지", "기록", [])
        assert outcome.ok
        assert outcome.result is not None
        assert outcome.result.writing_style == ("짧게",)

    def test_if_a_string_comes_where_an_array_belongs_a_verdict_is_impossible(self, tmp_path: Path) -> None:
        body = '{"writing_style": "짧게 써라", "channel_facts": [], "corrections": [], "note": ""}'
        outcome = self._analyzer(body, tmp_path).analyze_channel("2026-09-16", "공지", "기록", [])
        assert outcome.failure is not None


class TestLearningAlsoUsesSameCallComponents:
    """Calling the runner directly skips FallbackEngine.run(), so switch, probe and state are lost."""

    def test_analysis_is_marked_as_batch(self, tmp_path: Path) -> None:
        """If a batch nobody waits on spends the fallback recovery probe, human requests wait."""
        from slack_cli_agent.engine.base import CallOrigin

        received: list[object] = []

        class recording_runner_part(EngineInvoker):
            def invoke(self, request: EngineRequest,
                       origin: CallOrigin = CallOrigin.INTERACTIVE) -> EngineResponse:
                received.append(origin)
                return EngineResponse(
                    ok=True, session_id=None, model_actual=None,
                    body='{"writing_style": [], "channel_facts": [], "corrections": [], "note": ""}',
                    elapsed=0.0, turns=None, usage=None,
                )

        analyzer = ProposalAnalyzer(
            recording_runner_part(), model="m", effort="low", workdir=tmp_path, bot_name="봇",
        )
        outcome = analyzer.analyze_channel("2026-09-16", "공지", "기록", [])

        assert outcome.ok, "응답을 못 읽으면 어느 경로로 갔는지도 못 믿는다"
        assert received == [CallOrigin.BACKGROUND]

    def test_analysis_does_not_call_executor_directly(self) -> None:
        import inspect

        body = inspect.getsource(ProposalAnalyzer)
        assert "_runner.run(" not in body
        assert "_invoker.invoke(" in body

    def test_in_switched_state_the_secondary_engine_handles_the_analysis(self, tmp_path: Path) -> None:
        from slack_cli_agent.engine.runner import FallbackEngine, FallbackInvoker
        from slack_cli_agent.engine.switcher import EngineSwitcher

        primary, secondary = FakeEngine(), named(FakeEngine, "2차")()
        runner = make_runner(analysis_stdout(channel_facts=["사실"]))
        switcher = EngineSwitcher(tmp_path / "engine_state.json")
        switcher.begin_switch("weekly limit", engine_name="2차")
        switcher.approve()
        invoker = FallbackInvoker(FallbackEngine(primary, secondary, switcher, runner))

        analyzer = ProposalAnalyzer(
            invoker, model="m", effort="low", workdir=tmp_path, bot_name="봇",
        )
        outcome = analyzer.analyze_channel("2026-09-16", "공지", "기록", [])

        assert outcome.ok
        assert len(secondary.built_requests) == 1
        assert primary.built_requests == []


class TestLearningAnalysisAlsoRecordsPerModelUsage:
    """Nightly learning batch engine calls must also land in the per-model totals."""

    class _caller(EngineInvoker):
        def __init__(self, response: EngineResponse) -> None:
            self.response = response

        def invoke(self, request: EngineRequest, origin: CallOrigin = CallOrigin.INTERACTIVE) -> EngineResponse:
            return self.response

    def _response(self, model_usage) -> EngineResponse:
        return EngineResponse(
            ok=True, body=json.loads(analysis_stdout())["result"], session_id="s-learn",
            model_actual=None, elapsed=0.0, turns=None, usage=None, raw={},
            engine="claude", model_usage=model_usage,
        )

    def test_the_per_model_table_is_left_as_a_cost_row(self, tmp_path: Path) -> None:
        from slack_cli_agent.engine.base import MODEL_USAGE_KEY, ModelUsage
        from slack_cli_agent.observability.audit import ENGINE_SPEND_KIND

        audit = record_audit()
        analyzer = ProposalAnalyzer(
            self._caller(self._response({"claude-opus-4": ModelUsage(output_tokens=11, cost_usd=0.2)})),
            model="m", effort="low", workdir=tmp_path, bot_name="봇", audit=audit.record,
        )
        assert analyzer.analyze_channel("2026-09-14", "공지", "기록 본문", []).ok
        [(kind, row)] = audit.audit_records
        assert kind == ENGINE_SPEND_KIND
        assert row["purpose"] == "learning_analysis"
        assert row[MODEL_USAGE_KEY]["claude-opus-4"]["output_tokens"] == 11
        assert row["session_id"] == "s-learn"

    def test_nothing_is_left_when_there_is_no_table(self, tmp_path: Path) -> None:
        audit = record_audit()
        analyzer = ProposalAnalyzer(
            self._caller(self._response(None)),
            model="m", effort="low", workdir=tmp_path, bot_name="봇", audit=audit.record,
        )
        analyzer.analyze_channel("2026-09-14", "공지", "기록 본문", [])
        assert audit.audit_records == []

    def test_ops_assembly_passes_audit_recorder(self, tmp_path: Path) -> None:
        from test_application import FakeSlackClient, write_profile

        from slack_cli_agent.core.application import Application

        app = Application(write_profile(tmp_path), FakeSlackClient())
        analyzer = app.learning_batch()._builder._analyzer  # type: ignore[attr-defined]
        assert isinstance(analyzer, ProposalAnalyzer)
        assert analyzer._audit is not None
