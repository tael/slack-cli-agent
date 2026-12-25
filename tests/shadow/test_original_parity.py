"""Parity checks that pin the constants and decision rules of the original bot."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from engine_support import named

from slack_cli_agent.auth.policy import EFFORT_LEVELS, OWNER_EFFORT_MIN
from slack_cli_agent.auth.principal import TrustLevel
from slack_cli_agent.config.channel import CHAT_DEFAULT
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.base import (
    Engine,
    EngineRequest,
    EngineResponse,
    UsageLimit,
)
from slack_cli_agent.engine.runner import EngineRunner, FallbackEngine
from slack_cli_agent.engine.switcher import EngineSwitcher
from slack_cli_agent.engine.transcript import SessionTranscriptReader, TranscriptEvent
from slack_cli_agent.guard.watch import (
    PROMISE_WITHOUT_WATCH_RE,
    WATCH_DONE_TAG,
    WATCH_MARK_EMOJI,
    WATCH_RE,
    WATCH_STILL_TAG,
)
from slack_cli_agent.observability.slow_report import SessionContextCalculator
from slack_cli_agent.reliability.catchup import (
    CATCHUP_ALERT_AFTER_SEC,
    CATCHUP_MAX_THREADS_PER_CHANNEL,
    CATCHUP_RETRY_BACKOFF,
    DONE_EMOJI,
)
from slack_cli_agent.reliability.health import SOCKET_ERROR_WINDOW_SEC
from slack_cli_agent.render.blocks import SPLIT_MARKER, BlockBuilder
from slack_cli_agent.render.splitter import ATOMIC_HEADS
from slack_cli_agent.review.base import REVIEW_SPLIT
from slack_cli_agent.slack.attachments import AttachmentStore, DownloadResult
from slack_cli_agent.slack.gate import ASKED_BACK, REACTION_MAX_LEN, ResponseGate
from slack_cli_agent.slack.reactions import (
    DEBUG_TRACE_EMOJI,
    FORMAT_REVIEW_EMOJI,
    POSTMORTEM_EMOJI,
    SILENT_MARK_EMOJI,
    UNFINISHED_EMOJI,
)

SETTINGS = RuntimeSettings()


class TestTimeoutAndWaitConstants:
    """Must match the original."""

    def test_engine_execution_timeout_is_900_seconds(self) -> None:
        assert SETTINGS.request_timeout_sec == 900

    def test_the_slow_request_report_threshold_is_800_seconds(self) -> None:
        assert SETTINGS.slow_report_sec == 800

    def test_sleep_gap_suspicion_threshold_is_30_seconds(self) -> None:
        assert SETTINGS.sleep_gap_suspect_sec == 30


class TestConcurrencyAndOutputConstants:
    """Must match the original."""

    def test_the_concurrent_handling_upper_bound_is_10(self) -> None:
        assert SETTINGS.max_concurrent == 10

    def test_plain_channel_chunk_upper_bound_is_3500_chars(self) -> None:
        assert SETTINGS.slack_chunk == 3500

    def test_the_rich_channel_markdown_block_limit_is_12000_chars(self) -> None:
        assert SETTINGS.markdown_block_limit == 12000


class TestSessionRetentionPeriod:
    """Must match the original."""

    def test_thread_level_session_retention_is_24_hours(self) -> None:
        assert SETTINGS.session_ttl_hours == 24

    def test_channel_level_session_retention_is_7_days(self) -> None:
        assert SETTINGS.channel_session_ttl_days == 7


class TestCatchupWindowConstants:
    """Must match the original."""

    def test_catchup_default_window_is_7200_seconds(self) -> None:
        assert SETTINGS.catchup_window_sec == 7200

    def test_catchup_max_window_is_86400_seconds(self) -> None:
        assert SETTINGS.catchup_max_window_sec == 86400

    def test_thread_catchup_window_is_7_days(self) -> None:
        assert SETTINGS.catchup_thread_lookback_sec == 7 * 86400

    def test_slack_read_delay_grace_is_120_seconds(self) -> None:
        assert SETTINGS.catchup_grace_sec == 120


class TestTranscriptReadingConstants:
    """Must match the original."""

    def test_record_read_retries_3_times(self) -> None:
        assert SETTINGS.history_read_tries == 3

    def test_wait_between_record_read_retries_is_2_seconds(self) -> None:
        assert SETTINGS.history_read_pause_sec == 2.0

    def test_record_read_minimum_interval_is_2_seconds(self) -> None:
        # Called too fast, Slack answers ok with an empty list instead of 429.
        assert SETTINGS.history_min_interval_sec == 2.0

    def test_max_messages_in_record_is_40(self) -> None:
        assert SETTINGS.history_max_msgs == 40

    def test_max_characters_in_record_is_12000(self) -> None:
        assert SETTINGS.history_max_chars == 12000

    def test_the_upper_bound_of_threads_chained_by_links_is_3(self) -> None:
        assert SETTINGS.linked_thread_max == 3


class TestSocketStabilityConstants:
    """Must match the original."""

    def test_state_check_interval_is_30_seconds(self) -> None:
        assert SETTINGS.health_interval_sec == 30

    def test_the_shutdown_grace_is_330_seconds(self) -> None:
        assert SETTINGS.shutdown_grace_sec == 330

    def test_reconnection_upper_bound_is_4(self) -> None:
        assert SETTINGS.socket_reconnect_limit == 4

    def test_socket_error_upper_bound_is_8(self) -> None:
        assert SETTINGS.socket_error_limit == 8

    def test_socket_error_aggregation_window_is_180_seconds(self) -> None:
        assert SOCKET_ERROR_WINDOW_SEC == 180


class TestWatchQueueConstants:
    """Must match the original."""

    def test_watch_check_period_is_300_seconds(self) -> None:
        assert SETTINGS.watch_check_interval_sec == 300

    def test_watch_job_min_interval_is_300_seconds(self) -> None:
        assert SETTINGS.watch_job_min_gap_sec == 300

    def test_watch_job_max_lifetime_is_24_hours(self) -> None:
        assert SETTINGS.watch_job_max_age_sec == 24 * 3600


class TestLateRewriteConstants:
    """Must match the original."""

    def test_the_late_rewrite_minimum_ratio_is_0_6(self) -> None:
        assert SETTINGS.late_rewrite_min_ratio == 0.6

    def test_the_late_rewrite_minimum_character_count_is_200(self) -> None:
        assert SETTINGS.late_rewrite_min_chars == 200


class TestProgressDisplayConstants:
    """Must match the original."""

    def test_the_progress_display_refresh_interval_is_3_seconds(self) -> None:
        assert SETTINGS.progress_tick_sec == 3

    def test_the_progress_display_idle_verdict_is_45_seconds(self) -> None:
        assert SETTINGS.progress_idle_sec == 45


class TestEffortLevelsAndOwnerFloor:
    """Must match the original."""

    def test_effort_step_order_and_composition_same(self) -> None:
        assert EFFORT_LEVELS == ("low", "medium", "high", "xhigh", "max")

    def test_owner_effort_floor_is_medium(self) -> None:
        assert OWNER_EFFORT_MIN == "medium"


class TestChatModeDefaults:
    def test_channel_default_conversation_volume_is_normal(self) -> None:
        assert CHAT_DEFAULT == "normal"


class TestAttachmentStorageConstants:
    """Must match the original; these values moved onto AttachmentStore defaults."""

    def _store(self, tmp_path: Path) -> AttachmentStore:
        return AttachmentStore(
            attach_dir=tmp_path,
            token_provider=lambda: "tok",
            downloader=lambda url, token: DownloadResult(content_type="text/plain", data=b""),
        )

    def test_max_attachment_file_count_is_5(self, tmp_path: Path) -> None:
        assert self._store(tmp_path)._max_files == 5

    def test_max_attachment_bytes_is_20_megabytes(self, tmp_path: Path) -> None:
        assert self._store(tmp_path)._max_bytes == 20 * 1024 * 1024

    def test_attachment_retention_period_is_48_hours(self, tmp_path: Path) -> None:
        assert self._store(tmp_path)._keep_hours == 48


class TestStatusMarkerEmoji:
    """Must match the original."""

    def test_silence_marker_emoji_is_zipper_mouth_face(self) -> None:
        assert SILENT_MARK_EMOJI == "zipper_mouth_face"

    def test_done_marker_set_contains_check_and_silence(self) -> None:
        assert frozenset({"white_check_mark", "zipper_mouth_face"}) == DONE_EMOJI

    def test_the_unfinished_marker_set_is_eyes_hourglass_x(self) -> None:
        assert frozenset({"eyes", "hourglass", "x"}) == UNFINISHED_EMOJI

    def test_postmortem_emoji_is_dango(self) -> None:
        assert POSTMORTEM_EMOJI == "dango"

    def test_the_debug_trace_emoji_is_brain(self) -> None:
        assert DEBUG_TRACE_EMOJI == "brain"

    def test_format_check_emoji_is_pencil2(self) -> None:
        assert FORMAT_REVIEW_EMOJI == "pencil2"


class TestCheckSeparator:
    def test_postmortem_debug_format_check_separators_are_all_equal(self) -> None:
        assert REVIEW_SPLIT == "===상세==="


class TestWatchTagAndRegex:
    """Must match the original."""

    def test_watch_done_tag_is_the_same(self) -> None:
        assert WATCH_DONE_TAG == "[[WATCH_DONE]]"

    def test_watch_still_tag_is_the_same(self) -> None:
        assert WATCH_STILL_TAG == "[[WATCH_STILL]]"

    def test_watch_mark_emoji_is_mag(self) -> None:
        assert WATCH_MARK_EMOJI == "mag"

    def test_watch_tag_regex_pattern_original_text_is_the_same(self) -> None:
        # Compare behaviour on the same inputs, not the pattern text.
        original = re.compile(r"\n{0,2}\[\[WATCH(?:@(?P<due>\d{4}-\d{2}-\d{2}))?:\s*(?P<desc>.+?)\s*\]\]\s*\Z")
        for text in (
            "답\n\n[[WATCH: dag_id=a run_id=b 확인]]",
            "답\n[[WATCH@2026-09-26: 그날 확인할 대상]]\n",
        ):
            want, got = original.search(text), WATCH_RE.search(text)
            assert want and got
            assert (got.group("due"), got.group("desc")) == (want.group("due"), want.group("desc"))
        got = WATCH_RE.search("답\n[[WATCH: 대상]]\n[[RECIPIENT:ASKER]]")
        assert got and got.group("desc") == "대상"

    def test_empty_promise_detection_regex_original_text_is_same(self) -> None:
        original = (
            r"(지켜보|끝나면|완료되면|확인되면|반영되면|반영후|배포\s*후|결과가\s*나오"
            r"|나오는\s*대로|돌고\s*있|들어오는\s*대로|회신이\s*(들어오|오)|나오면)"
            r"[^\n]{0,60}?(보고|말씀|알려|다시\s*답|올리|공유|정리해|전달|내겠|드리겠)"
        )
        assert PROMISE_WITHOUT_WATCH_RE.pattern.startswith(original + "|")
        assert PROMISE_WITHOUT_WATCH_RE.search("끝나면 결과를 보고드리겠습니다")
        assert PROMISE_WITHOUT_WATCH_RE.search("집계 결과를 공유 예정")


class TestFollowUpQuestionAndBackchannelVerdict:
    """Must match the original."""

    def test_asked_back_regex_original_text_is_same(self) -> None:
        assert ASKED_BACK.pattern == r"(?:[?？]|까요|을까|ㄹ까|나요|린가요|드릴까)[\s.!*_~]*$"
        original = re.compile(r"(?:[?？]|까요|을까|ㄹ까|나요|린가요|드릴까)[\s.!]*$")
        for text in ("진행할까요?", "이걸로 할까요.", "맞나요 !", "보고드림."):
            assert bool(ASKED_BACK.search(text)) == bool(original.search(text))
        assert ASKED_BACK.search("**옵션 2로 진행할까요?**")

    def test_the_max_length_of_a_reaction_is_120_chars(self) -> None:
        assert REACTION_MAX_LEN == 120

    def test_agreement_is_approval_where_bot_asked_back(self) -> None:
        gate = ResponseGate()
        assert gate.worth_answering("ㅇㅇ", bot_asked=True) is True

    def test_parenthesized_muttering_is_filtered_even_at_re_asked_slot(self) -> None:
        """Order matters: the self-talk check runs before the bot_asked check."""
        gate = ResponseGate()
        assert gate.worth_answering("(하품)", bot_asked=True) is False


class TestSplitMarkerAndConstants:
    """Must match the original."""

    def test_atomic_chunk_head_is_table_codeblock_or_quote(self) -> None:
        assert ATOMIC_HEADS == ("|", "```", ">")

    def test_split_markers_are_same(self) -> None:
        assert SPLIT_MARKER == "<<<SPLIT>>>"

    def test_aux_line_max_lines_is_3(self) -> None:
        assert BlockBuilder.CONTEXT_MAX_LINES == 3

    def test_aux_line_max_chars_is_120(self) -> None:
        assert BlockBuilder.CONTEXT_MAX_CHARS == 120


class TestCatchupRetryConstants:
    """Must match the original."""

    def test_retry_wait_interval_is_same(self) -> None:
        assert CATCHUP_RETRY_BACKOFF == (30, 60, 120, 300, 600)

    def test_alert_threshold_is_1800_seconds(self) -> None:
        assert CATCHUP_ALERT_AFTER_SEC == 1800

    def test_max_threads_per_channel_is_the_larger_of_two_source_values(self) -> None:
        """The original kept two separate caps; the merged value is the larger one, not 20."""
        assert CATCHUP_MAX_THREADS_PER_CHANNEL == 60

    def test_done_marker_set_is_same_in_catchup_module_too(self) -> None:
        assert frozenset({"white_check_mark", "zipper_mouth_face"}) == DONE_EMOJI


class TestEngineProbeIntervalAndWording:
    """Must match the original."""

    def test_default_executor_recheck_interval_is_600_seconds(self) -> None:
        assert EngineSwitcher.DEFAULT_PROBE_INTERVAL_SEC == 600.0

    def test_probe_prompt_phrase_is_the_same(self) -> None:
        assert FallbackEngine.PROBE_PROMPT == "준비됐으면 OK 두 글자만 답해라."




class FakeCompleted:
    def __init__(self, stdout: str = "", stderr: str = "", returncode: int = 0) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


class RecordingEngine(Engine):
    name = "fake"

    def __init__(self, profile, settings, response: EngineResponse | None = None) -> None:
        super().__init__(profile, settings)
        self._response = response

    def build_command(self, request: EngineRequest) -> list[str]:
        return ["fake-bin", request.prompt]

    def parse(self, stdout: str, stderr: str, returncode: int) -> EngineResponse:
        if self._response is not None:
            return self._response
        return EngineResponse(
            ok=(returncode == 0),
            body=stdout,
            session_id=None,
            model_actual=None,
            elapsed=0.0,
            turns=None,
            usage=None,
        )

    def new_session_id(self) -> str:
        return "fake-session"

    def detect_usage_limit(self, response: EngineResponse) -> UsageLimit | None:
        if response.failure_reason == "usage_limit":
            return UsageLimit(detail=response.body, source="hint")
        return None


def _profile(tmp_path: Path) -> Profile:
    return Profile.from_dict(
        {
            "name": "example",
            "primary_engine": {"type": "claude", "binary": "claude", "model": "claude-sonnet-5"},
            "fallback_engine": {"type": "codex", "binary": "codex", "model": "gpt-5.6-sol", "options": {}},
            "owner_user_id": "U1",
            "troubleshoot_channel": "C1",
            "state_dir": str(tmp_path / "state"),
        }
    )


def _request(workdir: Path) -> EngineRequest:
    return EngineRequest(
        prompt="안녕",
        system_prompt="",
        session_id="s",
        resume=False,
        model="claude-sonnet-5",
        effort="medium",
        workdir=workdir,
        readable_dirs=(),
        trust_level=TrustLevel.GENERAL,
    )


class TestEngineProbeTimeout:
    def test_the_alternate_executor_probe_call_uses_a_120_second_timeout(self, tmp_path: Path) -> None:
        """The original's probe timeout applies only to probe calls; normal requests keep the full timeout."""
        limit_response = EngineResponse(
            ok=False,
            body="한도 소진",
            session_id=None,
            model_actual=None,
            elapsed=0,
            turns=None,
            usage=None,
            failure_reason="usage_limit",
        )
        probe_ok = EngineResponse(
            ok=True, body="OK", session_id=None, model_actual=None, elapsed=0, turns=None, usage=None
        )
        profile = _profile(tmp_path)
        primary = named(RecordingEngine, "claude")(profile, SETTINGS, response=limit_response)
        secondary = named(RecordingEngine, "codex")(profile, SETTINGS, response=probe_ok)
        switcher = EngineSwitcher(tmp_path / "engine_state.json")

        seen_timeouts: list[Any] = []

        def fake_subprocess(cmd, cwd, timeout, env=None):
            seen_timeouts.append(timeout)
            return FakeCompleted(stdout="", returncode=0)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess)
        fallback = FallbackEngine(primary, secondary, switcher, runner)

        fallback.run(_request(tmp_path))

        assert len(seen_timeouts) == 3
        assert seen_timeouts[0] == SETTINGS.request_timeout_sec
        assert seen_timeouts[1] == 120
        assert seen_timeouts[2] == SETTINGS.request_timeout_sec


class TestUsageDisplayRules:
    """The original's limit tables stay empty here; filling them emits usage rows in every profile."""

    def test_context_limit_table_default_value_is_empty(self) -> None:
        # A guessed limit would produce a made-up ratio.
        assert dict(RuntimeSettings().context_limit) == {}

    def test_default_of_usage_exposure_channel_is_empty(self) -> None:
        # Real channel ids come from the profile, not from here.
        assert RuntimeSettings().owner_only_channels == frozenset()

    def test_does_not_output_the_ratio_when_the_limit_is_unknown(self) -> None:
        """A made-up limit for an unlisted model would give a wrong near-exhaustion verdict."""

        class empty_record(SessionTranscriptReader):
            def read(self, session_id: str) -> list[TranscriptEvent]:
                return []

        calculator = SessionContextCalculator(context_limit={})
        assert calculator.compute(empty_record(), "s1", model="어떤모델").limit is None
