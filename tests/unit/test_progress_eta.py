from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.observability.eta import (
    EtaHistory,
    EtaProgress,
    HistoryStats,
    estimate_range,
    eta_now,
    format_duration,
    format_elapsed_line,
    heuristic_range,
)
from slack_cli_agent.observability.progress import (
    CARD_DUE_SEC,
    EARLY_SEC,
    IDLE_TEXT,
    EtaCard,
    ProgressSession,
    ProgressTracker,
)
from slack_cli_agent.slack.progress import (
    DeferredCardSink,
    FallbackProgressSink,
    SlackProgressSink,
    SlackTaskCardProgressSink,
)

# 07:13:20 in the display timezone.
T0 = 1700000000.0


def _text(**given: Any) -> str:
    return eta_now(**given).text


def _write_audit(path: Path, workflow: str, elapsed: list[float]) -> None:
    rows = [{"kind": "request", "route_workflow_id": workflow, "elapsed": value} for value in elapsed]
    rows.append({"kind": "other", "route_workflow_id": workflow, "elapsed": 9999})
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\nnot json\n", encoding="utf-8")


class TestHeuristic:
    def test_base_steps_and_calls_scale_the_range(self) -> None:
        low, high = heuristic_range(step_total=2, tool_calls=5)
        base = 20 + 2 * 45 + 5 * 8
        assert (low, high) == (base * 0.7, base * 1.5)

    def test_no_history_uses_the_heuristic_alone(self) -> None:
        assert estimate_range(None, 1, 0) == heuristic_range(1, 0)


class TestHistory:
    def test_median_and_p75_per_workflow_ignoring_other_kinds(self, tmp_path: Path) -> None:
        audit = tmp_path / "audit.jsonl"
        _write_audit(audit, "deep", [10, 20, 30, 40, 100])
        stats = EtaHistory(audit).stats_for("deep")
        assert stats == HistoryStats(median=30, p75=40, count=5, durations=(10, 20, 30, 40, 100))

    def test_too_few_samples_falls_back_to_the_heuristic(self, tmp_path: Path) -> None:
        audit = tmp_path / "audit.jsonl"
        _write_audit(audit, "deep", [10, 20, 30, 40])
        assert EtaHistory(audit).stats_for("deep") is None

    def test_missing_file_and_unknown_workflow_give_none(self, tmp_path: Path) -> None:
        assert EtaHistory(tmp_path / "none.jsonl").stats_for("deep") is None
        assert EtaHistory(None).stats_for("deep") is None
        audit = tmp_path / "audit.jsonl"
        _write_audit(audit, "deep", [1, 2, 3, 4, 5])
        assert EtaHistory(audit).stats_for("") is None

    def test_cache_reloads_only_when_the_file_changes(self, tmp_path: Path) -> None:
        audit = tmp_path / "audit.jsonl"
        _write_audit(audit, "deep", [10, 20, 30, 40, 100])
        history = EtaHistory(audit)
        assert history.stats_for("deep") is not None
        audit.write_text("", encoding="utf-8")
        stat = audit.stat()
        os.utime(audit, (stat.st_atime, stat.st_mtime + 5))
        assert history.stats_for("deep") is None

    def test_history_raises_the_range_floor_and_ceiling(self) -> None:
        stats = HistoryStats(median=78, p75=200, count=50)
        low, high = estimate_range(stats)
        heur_low, heur_high = heuristic_range()
        assert low == 78
        assert high == 200
        assert low > heur_low and high > heur_high

    def test_heuristic_ceiling_wins_when_larger_than_p75(self) -> None:
        stats = HistoryStats(median=20, p75=30, count=50)
        low, high = estimate_range(stats, step_total=3)
        assert high == heuristic_range(3)[1]
        assert low >= 20


class TestFormat:
    def test_seconds_round_to_ten_and_minutes_to_whole(self) -> None:
        assert format_duration(4) == "10초"
        assert format_duration(44) == "40초"
        assert format_duration(59) == "60초"
        assert format_duration(60) == "1분"
        assert format_duration(89) == "1분"
        assert format_duration(90) == "2분"

    def test_narrow_range_reads_as_one_estimate_with_finish_time(self) -> None:
        text = _text(started_at=T0, now=T0)
        assert text == "예상 ~20초 · 완료 예정 07:13"

    def test_wide_range_shows_both_ends_in_one_unit(self) -> None:
        stats = HistoryStats(median=60, p75=200, count=50)
        text = _text(started_at=T0, now=T0, workflow_id="deep", history=_FixedHistory(stats))
        assert text.startswith("예상 1~3분 · 완료 예정 ")

    def test_finish_time_is_the_midpoint_after_start(self) -> None:
        stats = HistoryStats(median=130, p75=130, count=50)
        text = _text(started_at=T0, now=T0, workflow_id="deep", history=_FixedHistory(stats))
        # (130 + 195) / 2 = 162s after 07:13:20 is 07:16:02.
        assert text == "예상 ~3분 · 완료 예정 07:16"

    def test_elapsed_line(self) -> None:
        assert format_elapsed_line(72) == "소요 1분 12초"
        assert format_elapsed_line(8) == "소요 8초"


class _FixedHistory(EtaHistory):
    def __init__(self, stats: HistoryStats) -> None:
        super().__init__(None)
        self._fixed = stats

    def stats_for(self, workflow_id: str) -> HistoryStats | None:
        return self._fixed


class TestOverrun:
    def test_recomputes_from_the_measured_pace_of_finished_steps(self) -> None:
        # 3 steps in total, 1 done after 300s: 2 left at 300s each is 600s, 10 minutes.
        text = _text(started_at=T0, now=T0 + 300, progress=EtaProgress(3, 1))
        assert text == "예상 초과 · 남은 2단계 기준 ~10분 · 완료 예정 07:28"

    def test_without_a_known_step_count_it_still_names_a_finish_time(self) -> None:
        for progress in (EtaProgress(), EtaProgress(3, 0), EtaProgress(0, 0, 500)):
            text = _text(started_at=T0, now=T0 + 600, progress=progress)
            assert text == "예상 초과 · 총 ~15분 · 완료 예정 07:28"

    def test_the_rest_is_judged_from_past_requests_that_ran_this_long(self) -> None:
        stats = HistoryStats(20, 40, 25, (*[20.0] * 20, 300.0, 400.0, 420.0, 500.0, 900.0))
        text = _text(started_at=T0, now=T0 + 120, workflow_id="deep", history=_FixedHistory(stats))
        assert text == "예상 초과 · 총 ~7분 · 완료 예정 07:20"


    def test_a_request_past_the_first_minute_is_not_compared_with_short_ones(self) -> None:
        stats = HistoryStats(20, 200, 25, (*[20.0] * 15, 200.0, 200.0, 300.0, 300.0, 300.0, 600.0, 600.0))
        eta = eta_now(started_at=0, now=100, workflow_id="deep", history=_FixedHistory(stats))
        assert eta.finish == 300


class TestRecordedCard:
    def test_a_finish_time_counts_only_once_slack_took_the_card(self, tmp_path: Path) -> None:
        card = EtaCard()
        sink = DeferredCardSink(SlackTaskCardProgressSink(_FakeClient(), "C1", "1.0"))
        tracker = ProgressTracker(RuntimeSettings(), now=_Clock())
        session = ProgressSession(tracker, sink, tmp_path / "p.log", 0.01, card)
        tracker.start()
        session._publish_eta()
        assert card.audit_fields() == {}
        sink.append(["파일 읽는 중"])
        session._publish_eta()
        assert card.audit_fields()["eta_card"]["first_sec"] == 0

    def test_a_long_request_without_a_tool_call_still_gets_a_card(self, tmp_path: Path) -> None:
        client, card, clock = _FakeClient(), EtaCard(), _Clock()
        sink = DeferredCardSink(FallbackProgressSink(
            lambda: SlackTaskCardProgressSink(client, "C1", "1.0"), lambda: SlackProgressSink(client, "C1", "1.0")))
        tracker = ProgressTracker(RuntimeSettings(), now=clock)
        session = ProgressSession(tracker, sink, tmp_path / "p.log", 0.01, card)
        tracker.start()
        clock.value = T0 + CARD_DUE_SEC - 1
        session._publish_eta()
        assert client.posted == []
        clock.value = T0 + CARD_DUE_SEC
        session._publish_eta()
        session._publish_eta()
        assert len(client.posted) == 1
        assert "완료 예정" in _items(client.posted[0])[0] and _items(client.posted[0])[1] == IDLE_TEXT
        noted = card.audit_fields()["eta_card"]
        assert noted["first_sec"] == CARD_DUE_SEC < EARLY_SEC
        sink.append(["파일 읽는 중"])
        assert len(client.posted) == 1 and _items(client.updated[-1])[-1] == "파일 읽는 중"

    def test_the_early_finish_time_is_the_last_one_of_the_first_minutes(self) -> None:
        card = EtaCard()
        for at, finish in ((8, 40), (110, 300), (200, 800)):
            card.note(at, finish)
        assert card.audit_fields() == {"eta_card": {"first_sec": 8, "early_finish_sec": 300}}


class _Clock:
    def __init__(self) -> None:
        self.value = T0

    def __call__(self) -> float:
        return self.value


class _FakeClient:
    def __init__(self) -> None:
        self.posted: list[dict[str, Any]] = []
        self.updated: list[dict[str, Any]] = []

    def chat_postMessage(self, **kwargs: Any) -> dict[str, str]:
        self.posted.append(kwargs)
        return {"ts": "9.1"}

    def chat_update(self, **kwargs: Any) -> None:
        self.updated.append(kwargs)


def _items(call: dict[str, Any]) -> list[str]:
    elements = call["blocks"][0]["details"]["elements"][0]["elements"]
    return [item["elements"][0]["text"] for item in elements]


class TestTrackerStepInfo:
    def test_step_labels_and_tool_calls_feed_the_estimate(self, tmp_path: Path) -> None:
        clock = _Clock()
        tracker = ProgressTracker(RuntimeSettings(), now=clock)
        tracker.start()
        log_path = tmp_path / "p.log"
        log_path.write_text(
            json.dumps({"tool": "Read"}) + "\n"
            + json.dumps({"tool": "Bash", "step": "2/3 정리"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        tracker.poll(log_path)
        clock.value = T0 + 300
        eta = tracker.eta()
        assert eta is not None and eta.text.startswith("예상 초과 · 남은 2단계 기준")


class TestCard:
    def test_first_post_carries_the_eta(self, tmp_path: Path) -> None:
        client = _FakeClient()
        sink = SlackTaskCardProgressSink(client, "C1", "1.0")
        clock = _Clock()
        tracker = ProgressTracker(RuntimeSettings(), now=clock)
        session = ProgressSession(tracker, sink, tmp_path / "p.log", tick_sec=0.01)
        session.start()
        session.stop()
        first = _items(client.posted[0])
        assert first[0] == "예상 ~20초 · 완료 예정 07:13"
        assert first[1] == "작업 중"

    def test_done_card_swaps_the_eta_for_the_elapsed_time(self) -> None:
        client = _FakeClient()
        sink = SlackTaskCardProgressSink(client, "C1", "1.0")
        sink.set_eta("예상 ~20초 · 완료 예정 07:13")
        sink.open("작업 중")
        sink.set_eta("소요 1분 12초", final=True)
        sink.close()
        items = _items(client.updated[-1])
        assert items[0] == "소요 1분 12초"
        assert all("예상" not in item for item in items)
        assert client.updated[-1]["blocks"][0]["status"] == "complete"

    def test_changed_eta_redraws_a_posted_card(self) -> None:
        client = _FakeClient()
        sink = SlackTaskCardProgressSink(client, "C1", "1.0")
        sink.open("작업 중")
        sink.set_eta("예상 초과 · 재산정 중")
        assert _items(client.updated[-1])[0] == "예상 초과 · 재산정 중"
