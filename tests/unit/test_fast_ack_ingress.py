"""When the ingress process starts the fast ack, and that its applicability matches the worker's."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from identity_support import fake_identity
from job_queue_support import FakeJobQueue
from pipeline_builders import build_pipeline, make_ctx, ok_response
from pipeline_support import let_delegate, swap
from test_engine import FakeCompleted, RecordingEngine, claude_profile, pass_policy, request
from test_ingress import (
    FakeWebClient,
    RecordingAdminCommand,
    dm_event,
    make_channels,
    make_ingress,
    mention_event,
)

from slack_cli_agent.admin.router import AdminRouter
from slack_cli_agent.config.channel import ChannelConfig, ChannelRegistry
from slack_cli_agent.config.paths import StatePaths
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.context import RequestContext
from slack_cli_agent.core.fast_ack_wiring import ack_claims_for, fast_ack_for
from slack_cli_agent.core.pipeline_ack import AckTarget
from slack_cli_agent.core.spawn import InlineTaskSpawner
from slack_cli_agent.engine.runner import EngineRunner
from slack_cli_agent.guard.short_call import FEEDBACK, SHORT_CALL_ENV
from slack_cli_agent.slack.gate import ResponseGate
from slack_cli_agent.slack.listener import EventListener

#: Long enough not to read as a short reaction, which gets no ack.
REQUEST = "다음 주 일정을 정리해줘"


@pytest.fixture
def listener() -> EventListener:
    return EventListener(
        FakeWebClient(), ChannelRegistry(Path("/nonexistent.json")), ResponseGate(), identity=fake_identity(),
    )


class RecordingFastAck:
    def __init__(self, *, fail: bool = False) -> None:
        self.started: list[RequestContext] = []
        self._fail = fail

    def start(self, ctx: RequestContext) -> None:
        self.started.append(ctx)
        if self._fail:
            raise RuntimeError("boom")


def _ingress(tmp_path: Path, fast_ack: Any, queue: FakeJobQueue, listener: Any, **kwargs: Any) -> Any:
    ingress = make_ingress(
        listener=listener, queue=queue, admin_router=AdminRouter([RecordingAdminCommand()]), tmp_path=tmp_path,
        **kwargs,
    )
    ingress._fast_ack = fast_ack
    return ingress


class TestIngressStart:
    def test_off_by_default_nothing_is_called(self, listener: Any, tmp_path: Path) -> None:
        queue = FakeJobQueue()
        ingress = _ingress(tmp_path, None, queue, listener)
        ingress.handle_app_mention(mention_event())
        assert len(queue.enqueued) == 1

    def test_a_stored_request_starts_it_once_with_the_merged_request(self, listener: Any, tmp_path: Path) -> None:
        fast, queue = RecordingFastAck(), FakeJobQueue()
        _ingress(tmp_path, fast, queue, listener).handle_app_mention(mention_event(text="<@U_BOT> 일정"))
        assert [c.ts for c in fast.started] == ["1.0"] and fast.started[0].text == "일정"

    def test_a_request_already_stored_does_not_start_it(self, listener: Any, tmp_path: Path) -> None:
        fast = RecordingFastAck()
        _ingress(tmp_path, fast, FakeJobQueue(enqueue_result=False), listener).handle_app_mention(mention_event())
        assert fast.started == []

    def test_a_command_an_empty_request_and_a_refusal_do_not_start_it(self, listener: Any, tmp_path: Path) -> None:
        fast, queue = RecordingFastAck(), FakeJobQueue()
        ingress = _ingress(
            tmp_path, fast, queue, listener, channels=make_channels(tmp_path, {"C1": {"name": "x"}}),
        )
        ingress.handle_app_mention(mention_event(ts="1.1", text="<@U_BOT> !ping"))
        ingress.handle_app_mention(mention_event(ts="1.2", text="<@U_BOT>"))
        ingress.handle_message(dm_event(ts="1.3", user="U_STRANGER"))
        assert fast.started == [] and queue.enqueued == []

    def test_a_storage_failure_does_not_start_it(self, listener: Any, tmp_path: Path) -> None:
        fast = RecordingFastAck()
        _ingress(tmp_path, fast, FakeJobQueue(raise_on_enqueue=True), listener).handle_app_mention(mention_event())
        assert fast.started == []

    def test_an_exception_from_it_does_not_cost_the_accepted_mark(self, listener: Any, tmp_path: Path) -> None:
        # The service guards itself; this holds the ingress side of that bargain.
        fast = RecordingFastAck(fail=True)
        queue = FakeJobQueue()
        ingress = _ingress(tmp_path, fast, queue, listener)
        ingress.handle_app_mention(mention_event())
        assert len(queue.enqueued) == 1 and len(fast.started) == 1


def _pipeline(tmp_path: Path, channels: dict[str, ChannelConfig] | None, **knobs: Any) -> Any:
    pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path, channels=channels)
    swap(pipeline, plan_gate_responses=knobs.get("gate", 3))
    swap(pipeline, intake_ack=knobs.get("on", True))
    if knobs.get("delegates", True):
        let_delegate(pipeline)
    return pipeline, deps


class TestApplicabilityMatchesTheWorker:
    @pytest.mark.parametrize("knobs", [
        {}, {"on": False}, {"gate": 0}, {"delegates": False},
    ])
    @pytest.mark.parametrize("channel", [None, ChannelConfig(channel_id="C1", intake_ack=False),
                                         ChannelConfig(channel_id="C1", chat="active"),
                                         ChannelConfig(channel_id="C1", mode="chat")])
    @pytest.mark.parametrize("user", ["UOWNER", "U1"])
    def test_the_target_exists_exactly_when_the_worker_would_open_an_ack(
        self, tmp_path: Path, knobs: dict[str, Any], channel: ChannelConfig | None, user: str,
    ) -> None:
        pipeline, _deps = _pipeline(tmp_path, {"C1": channel} if channel else None, **knobs)
        ctx = make_ctx(user=user, text=REQUEST)
        basis = pipeline._basis.resolve(ctx)
        worker_side = pipeline._ack.applies(basis.tier, basis.config, basis.delegation)
        assert (pipeline.ack_target(ctx) is not None) is worker_side

    def test_the_default_setup_has_a_target_and_it_posts_like_the_worker(self, tmp_path: Path) -> None:
        pipeline, deps = _pipeline(tmp_path, None)
        ctx = make_ctx(user="UOWNER", text=REQUEST)
        target = pipeline.ack_target(ctx)
        assert target is not None
        target.post("확인할게요")
        assert deps["publisher"].posted[-1]["text"] == "확인할게요"
        assert deps["publisher"].posted[-1]["thread_ts"] == ctx.thread_ts

    @pytest.mark.parametrize(("text", "acked"), [("느려", False), ("고마워", False), ("배포해", True), ("왜?", True)])
    def test_a_short_reaction_gets_no_interim_ack(self, tmp_path: Path, text: str, acked: bool) -> None:
        pipeline, _deps = _pipeline(tmp_path, None)
        ctx = make_ctx(user="UOWNER", text=text)
        assert (pipeline.ack_target(ctx) is not None) is acked
        basis = pipeline._basis.resolve(ctx)
        env = {SHORT_CALL_ENV: FEEDBACK} if not acked else {}
        turn = SimpleNamespace(
            ctx=ctx, config=basis.config, tier=basis.tier, delegation=basis.delegation, start=0.0,
            tools=basis.tools, workdir=tmp_path, request=SimpleNamespace(engine_env=env, session_id=""),
        )
        assert (pipeline._ack.watcher(turn) is not None) is acked

    def test_the_watcher_reads_the_session_the_turn_has_after_a_retry(self, tmp_path: Path) -> None:
        pipeline, _deps = _pipeline(tmp_path, None)
        ctx = make_ctx(user="UOWNER", text=REQUEST)
        basis = pipeline._basis.resolve(ctx)
        asked: list[str] = []

        def transcript_file(_engine: str, session: str, _workdir: Path | None) -> None:
            asked.append(session)

        swap(pipeline, transcript_file=transcript_file)
        turn = SimpleNamespace(
            ctx=ctx, config=basis.config, tier=basis.tier, delegation=basis.delegation, start=0.0,
            tools=basis.tools, workdir=tmp_path, request=SimpleNamespace(engine_env={}, session_id="old"),
        )
        watcher = pipeline._ack.watcher(turn)
        assert watcher is not None
        turn.request = SimpleNamespace(engine_env={}, session_id="new")
        watcher._transcript()
        assert asked == ["new"]

    def test_building_the_target_posts_and_reads_nothing(self, tmp_path: Path) -> None:
        pipeline, deps = _pipeline(tmp_path, None)
        assert pipeline.ack_target(make_ctx(user="UOWNER", text=REQUEST)) is not None
        assert deps["publisher"].posted == [] and deps["audit"].records == []


class TestWiring:
    def test_claims_exist_only_when_fast_ack_is_on(self, tmp_path: Path) -> None:
        paths = StatePaths.for_bot("x", home=tmp_path)
        assert ack_claims_for(RuntimeSettings(), paths) is None
        assert ack_claims_for(RuntimeSettings(fast_ack=True), paths) is not None

    def test_defaults(self) -> None:
        settings = RuntimeSettings()
        assert settings.fast_ack is False and settings.fast_ack_timeout_sec == 6.0
        assert settings.fast_ack_min_chars == 20

    def test_the_short_request_cutoff_is_a_setting(self) -> None:
        assert RuntimeSettings().override({"fast_ack_min_chars": 0}).fast_ack_min_chars == 0

    def test_the_built_service_drops_a_short_request_before_the_pipeline_is_asked(self, tmp_path: Path) -> None:
        asked: list[str] = []
        target = AckTarget(post=lambda _text: "1.0")

        def ack_target(ctx: RequestContext) -> AckTarget:
            asked.append(ctx.text)
            return target

        pipeline = SimpleNamespace(ack_target=ack_target)
        app: Any = SimpleNamespace(
            settings=RuntimeSettings(fast_ack=True, fast_ack_min_chars=10),
            profile=SimpleNamespace(paths=StatePaths.for_bot("x", home=tmp_path)),
            pipeline=lambda: pipeline, client=object(), audit=lambda: SimpleNamespace(record=lambda *_a, **_k: None),
        )
        service = fast_ack_for(app, InlineTaskSpawner())
        assert service is not None
        short, long = make_ctx(text="응 고마워"), make_ctx(text="다음 주 일정을 정리해서 알려줘")
        assert service._ack_target(short) is None
        assert service._ack_target(long) is target
        assert asked == [long.text]

    def test_with_fast_ack_off_no_ack_service_is_built(self) -> None:
        app: Any = SimpleNamespace(settings=RuntimeSettings(), profile=SimpleNamespace(paths=None))
        assert fast_ack_for(app, InlineTaskSpawner()) is None

    def test_the_profile_settings_block_turns_it_on(self) -> None:
        assert RuntimeSettings().override({"fast_ack": True, "fast_ack_timeout_sec": 4}).fast_ack is True


class TestRunnerStripWithFastAck:
    class _Claude(RecordingEngine):
        name = "claude"

    @pytest.mark.parametrize(("main_ack", "fast_ack", "expected"), [
        (False, True, "본문"), (True, False, "본문"), (False, False, "ACK: 확인할게요\n본문"),
    ])
    def test_a_resumed_session_ack_line_is_stripped_when_either_option_is_on(
        self, tmp_path: Path, main_ack: bool, fast_ack: bool, expected: str,
    ) -> None:
        settings = RuntimeSettings(main_ack=main_ack, fast_ack=fast_ack)
        engine = self._Claude(claude_profile(tmp_path), settings)

        def fake(cmd: Any, cwd: Any, timeout: Any, env: Any = None) -> FakeCompleted:
            return FakeCompleted(stdout="ACK: 확인할게요\n본문", returncode=0)

        runner = EngineRunner(settings, subprocess_runner=fake, environment_policy=pass_policy())
        assert runner.run(engine, request()).body == expected
