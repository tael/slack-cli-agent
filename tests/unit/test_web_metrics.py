"""Web console metrics; values the audit rows do not carry come back as None or not_applicable, never 0."""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.config.channel import ChannelRegistry
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.engine.base import CONTEXT_RESET_RAW_KEY, TRUNCATED_RAW_KEY, USAGE_FIELDS
from slack_cli_agent.jobs.ports import JobStatus
from slack_cli_agent.observability.audit import REQUEST_KIND, IncidentKind
from slack_cli_agent.storage.database import Database
from slack_cli_agent.web import metrics as metrics_module
from slack_cli_agent.web.metrics import MetricsCollector

# bots is not here: /api/bots serves the roster, and metrics cover one bot only.
TOP_LEVEL_KEYS = {
    "generated_at", "window_days", "bot", "snapshot", "last_answer_kst",
    "channels", "responsiveness", "reliability", "quality", "usage", "followup",
    "tools", "queue_wait", "usage_block", "session_total", "payload", "dm",
}


def make_profile(tmp_path: Path, *, engine: str = "claude") -> Profile:
    state_dir = tmp_path / "bot"
    data = {
        "name": "example",
        "primary_engine": {"type": engine, "binary": "bin", "model": "model-x",
                            "model_owner": "model-owner"},
        "state_dir": str(state_dir),
        "owner_user_id": "U1",
        "troubleshoot_channel": "C1",
    }
    return Profile.from_dict(data)


def open_db(profile: Profile) -> Database:
    db = Database(profile.paths.database)
    db.migrate()
    return db


# Sentinel for a row lacking the key; "" and None instead mean the key is there with an empty value.
_UNSET = object()


def insert_request(
    db: Database,
    *,
    at: float,
    channel: str,
    thread_ts: str = "1.1",
    elapsed: float = 1.0,
    ok: bool = True,
    resumed: bool = False,
    model: str = "model-x",
    effort: str = "medium",
    first_reaction_sec: float | None = None,
    queue_wait_sec: float | None = None,
    usage: dict[str, object] | None = None,
    failure: str = "",
    user: object = _UNSET,
    turns: object = _UNSET,
    truncated: object = _UNSET,
    context_reset: object = _UNSET,
    context_reset_reason: str = "",
) -> None:
    payload: dict[str, object] = {
        "message_ts": thread_ts,
        "session_id": "sid",
        "resumed": resumed,
        "model": model,
        "effort": effort,
        "elapsed": elapsed,
        "ok": ok,
        "first_reaction_sec": first_reaction_sec,
        "queue_wait_sec": queue_wait_sec,
        "usage": usage,
    }
    if failure:
        payload["failure"] = failure
    if user is not _UNSET:
        payload["user"] = user
    if turns is not _UNSET:
        payload["turns"] = turns
    if truncated is not _UNSET:
        payload[TRUNCATED_RAW_KEY] = truncated
    if context_reset is not _UNSET:
        payload[CONTEXT_RESET_RAW_KEY] = context_reset
    if context_reset_reason:
        payload["context_reset_reason"] = context_reset_reason
    db.connect().execute(
        "INSERT INTO audit (at, kind, channel, thread_ts, payload) VALUES (?, ?, ?, ?, ?)",
        (at, REQUEST_KIND, channel, thread_ts, json.dumps(payload, ensure_ascii=False)),
    )


def insert_review(db: Database, *, kind: str, channel: str, target_ts: str, at: float) -> None:
    db.connect().execute(
        "INSERT INTO reviews (kind, channel, target_ts, at, result) VALUES (?, ?, ?, ?, ?)",
        (kind, channel, target_ts, at, json.dumps({"status": "완료"})),
    )


def insert_incident(
    db: Database,
    *,
    kind: str,
    at: float,
    channel: str = "C1",
    thread_ts: str = "1.1",
    **payload: object,
) -> None:
    db.connect().execute(
        "INSERT INTO audit (at, kind, channel, thread_ts, payload) VALUES (?, ?, ?, ?, ?)",
        (at, kind, channel, thread_ts, json.dumps(payload, ensure_ascii=False)),
    )


def insert_session(
    db: Database,
    *,
    scope: str,
    key: str,
    session_id: str,
    updated_at: float,
    created_at: float | None = None,
    model: str = "model-x",
    workdir: str = "",
) -> None:
    db.connect().execute(
        "INSERT INTO sessions (scope, key, session_id, engine, created_at, last_seen_ts,"
        " updated_at, workdir, model) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (scope, key, session_id, "claude", created_at or updated_at, "1.1",
         updated_at, workdir, model),
    )


def insert_job(db: Database, *, channel: str, status: str, message_ts: str) -> None:
    db.connect().execute(
        "INSERT INTO jobs (channel, thread_ts, message_ts, user_id, payload, status, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (channel, message_ts, message_ts, "U1", "{}", status, 0.0),
    )


def write_snapshot(profile: Profile, data: dict[str, object]) -> None:
    profile.paths.root.mkdir(parents=True, exist_ok=True)
    profile.paths.state_snapshot.write_text(json.dumps(data), encoding="utf-8")


class TestTopLevelKeys:
    def test_emits_same_top_level_keys_as_source(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        collector = MetricsCollector(profile, now=lambda: 1_000.0)
        result = collector.collect(days=7)
        assert set(result.keys()) == TOP_LEVEL_KEYS

    def test_window_days_comes_back_as_is(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        collector = MetricsCollector(profile, now=lambda: 1_000.0)
        result = collector.collect(days=3)
        assert result["window_days"] == 3

    def test_generated_at_is_kst_based_on_the_injected_clock(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        collector = MetricsCollector(profile, now=lambda: 1577804400.0)
        result = collector.collect(days=7)
        assert result["generated_at"] == "2020-01-01T00:00:00+09:00"


class TestSnapshotFreshnessRules:
    """Freshness threshold is 2.5x health_interval_sec; a shorter one reports unknown state every write cycle."""

    def test_knows_the_state_within_one_cycle(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        write_snapshot(profile, {"written_at": 1_000.0, "pid": 123})
        collector = MetricsCollector(profile, now=lambda: 1_035.0)
        snapshot = collector.collect(days=7)["snapshot"]
        assert snapshot["available"] is True

    def test_not_writing_for_over_two_cycles_means_state_unknown(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        write_snapshot(profile, {"written_at": 1_000.0, "pid": 123})
        collector = MetricsCollector(profile, now=lambda: 1_200.0)
        snapshot = collector.collect(days=7)["snapshot"]
        assert snapshot["available"] is False
        assert "지났다" in str(snapshot["reason"])

    def test_state_unknown_when_snapshot_file_missing(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        collector = MetricsCollector(profile, now=lambda: 1_000.0)
        snapshot = collector.collect(days=7)["snapshot"]
        assert snapshot["available"] is False
        assert snapshot["reason"] == "스냅샷 파일 없음"

    def test_the_last_value_is_not_read_as_current(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        write_snapshot(profile, {"written_at": 1_000.0, "pid": 999, "inflight": 5})
        collector = MetricsCollector(profile, now=lambda: 5_000.0)
        snapshot = collector.collect(days=7)["snapshot"]
        assert snapshot["available"] is False
        assert snapshot["pid"] == 999


class TestResponsiveness:
    def test_the_delay_median_and_count_are_reported(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        for i, elapsed in enumerate([5.0, 15.0, 400.0]):
            insert_request(db, at=1_000.0 + i, channel="C1", elapsed=elapsed)
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        responsiveness = collector.collect(days=7)["responsiveness"]
        assert responsiveness["count"] == 3
        assert responsiveness["median_sec"] == 15.0
        assert responsiveness["slow_count"] == 1

    def test_requests_outside_the_window_are_dropped(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        now = 10 * 86400.0
        insert_request(db, at=now - 8 * 86400, channel="C1", elapsed=5.0)
        insert_request(db, at=now - 1 * 86400, channel="C1", elapsed=9.0)
        collector = MetricsCollector(profile, now=lambda: now)
        responsiveness = collector.collect(days=7)["responsiveness"]
        assert responsiveness["count"] == 1
        assert responsiveness["median_sec"] == 9.0

    def test_first_reaction_sample_counts_only_instrumented_requests(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1", first_reaction_sec=2.0)
        insert_request(db, at=1_001.0, channel="C1", first_reaction_sec=None)
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        first_reaction = collector.collect(days=7)["responsiveness"]["first_reaction"]
        assert first_reaction["count"] == 1
        assert first_reaction["sample_pct"] == 50.0


class TestReliability:
    def test_reports_success_rate_and_failure_reason(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1", ok=True)
        insert_request(db, at=1_001.0, channel="C1", ok=False, failure="엔진 실행 실패")
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        reliability = collector.collect(days=7)["reliability"]
        assert reliability["total"] == 2
        assert reliability["ok"] == 1
        assert reliability["failed"] == 1
        assert reliability["success_pct"] == 50.0
        assert reliability["recent_failures"][0]["reason"] == "엔진 실행 실패"
        assert reliability["recent_failures"][0]["channel"] == "C1"

    def test_value_missing_from_the_audit_record_is_none(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        collector = MetricsCollector(profile, now=lambda: 1_000.0)
        reliability = collector.collect(days=7)["reliability"]
        assert reliability["context_reset"] is None
        assert reliability["restarts"] is None
        assert reliability["incidents"] == []

    def test_emits_truncation_count_and_ratio(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1", truncated=True)
        insert_request(db, at=1_001.0, channel="C1", truncated=False)
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        result = collector.collect(days=7)
        reliability = result["reliability"]
        assert reliability["truncated"] == 1
        assert reliability["truncated_pct"] == 50.0
        assert reliability["tracked_since"]["truncated"] is not None
        assert "reliability.truncated" not in result["bot"]["not_applicable"]

    def test_none_not_zero_before_truncation_record(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1")
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        result = collector.collect(days=7)
        reliability = result["reliability"]
        assert reliability["truncated"] is None
        assert reliability["truncated_pct"] is None
        assert reliability["tracked_since"]["truncated"] is None
        assert "reliability.truncated" in result["bot"]["not_applicable"]

    def test_emits_context_reset_count_and_ratio(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1", context_reset=True)
        insert_request(db, at=1_001.0, channel="C1", context_reset=False)
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        result = collector.collect(days=7)
        reliability = result["reliability"]
        assert reliability["context_reset"] == 1
        assert reliability["context_reset_pct"] == 50.0
        assert reliability["tracked_since"]["context_reset"] == metrics_module._kst(1_000.0)
        assert "reliability.context_reset" not in result["bot"]["not_applicable"]

    def test_a_guideline_change_reset_is_not_counted_as_a_broken_resumption(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1", context_reset=True,
                       context_reset_reason="threshold")
        insert_request(db, at=1_001.0, channel="C1", context_reset=True,
                       context_reset_reason="system_prompt")
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        reliability = collector.collect(days=7)["reliability"]
        assert reliability["context_reset"] == 1
        assert reliability["context_reset_pct"] == 50.0

    def test_none_not_zero_before_reset_record(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1")
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        result = collector.collect(days=7)
        reliability = result["reliability"]
        assert reliability["context_reset"] is None
        assert reliability["context_reset_pct"] is None
        assert reliability["tracked_since"]["context_reset"] is None
        assert "reliability.context_reset" in result["bot"]["not_applicable"]

    def test_first_appearance_of_reset_is_caught_in_record_outside_window_too(self, tmp_path: Path) -> None:
        """First-seen time is not bounded by the query window, so zero resets inside it is a real zero."""
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1", context_reset=False)
        collector = MetricsCollector(profile, now=lambda: 1_000_000.0)
        result = collector.collect(days=7)
        reliability = result["reliability"]
        assert reliability["context_reset"] == 0
        assert reliability["tracked_since"]["context_reset"] == metrics_module._kst(1_000.0)


class TestReviewLedgerBasedQuality:
    def test_counts_postmortem_count_per_channel(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1")
        insert_review(db, kind="postmortem", channel="C1", target_ts="1.1", at=1_000.0)
        insert_review(db, kind="postmortem", channel="C1", target_ts="1.2", at=1_001.0)
        insert_review(db, kind="format_review", channel="C1", target_ts="1.3", at=1_002.0)
        insert_review(db, kind="debug_trace", channel="C2", target_ts="1.4", at=1_003.0)
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        quality = collector.collect(days=7)["quality"]
        assert quality["postmortems_total"] == 2
        assert quality["format_reviews"] == 1
        assert quality["debug_traces"] == 1
        row = next(r for r in quality["postmortems_by_channel"] if r["channel"] == "C1")
        assert row["postmortems"] == 2
        assert row["requests"] == 1

    def test_the_item_count_of_the_correction_knowledge_file_is_counted(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        knowledge = profile.paths.knowledge
        knowledge.mkdir(parents=True)
        (knowledge / "_corrections.md").write_text(
            "- 첫 정정\n- 둘째 정정\n메모\n", encoding="utf-8",
        )
        collector = MetricsCollector(profile, now=lambda: 1_000.0)
        quality = collector.collect(days=7)["quality"]
        assert quality["corrections"] == 2

    def test_it_is_none_when_there_is_no_correction_file(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        collector = MetricsCollector(profile, now=lambda: 1_000.0)
        quality = collector.collect(days=7)["quality"]
        assert quality["corrections"] is None

    def test_zero_incidents_is_0_count_not_unjudgeable(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1")
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        quality = collector.collect(days=7)["quality"]
        assert quality["late_addendum"] == 0
        assert quality["wrong_addressee"] == 0
        assert quality["split_broken"] == 0
        assert quality["post_failed"] == 0
        assert quality["silent"] == 0
        assert quality["rewrites"] == 0


class TestNoWatchVerdictRate:
    def test_counts_each_verdict_category_and_computes_verdict_rate(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        for v, at in (("watch", 1_000.0), ("nowatch", 1_001.0),
                      ("nowatch", 1_002.0), ("missing", 1_003.0)):
            insert_incident(db, kind=IncidentKind.WATCH_VERDICT.value, at=at, verdict=v)
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        nowatch = collector.collect(days=7)["quality"]["nowatch"]
        assert nowatch["watch"] == 1
        assert nowatch["nowatch"] == 2
        assert nowatch["missing"] == 1
        assert nowatch["total"] == 4
        assert nowatch["decided_pct"] == 75.0
        assert nowatch["missing_pct"] == 25.0

    def test_verdict_outside_the_window_is_dropped(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_incident(db, kind=IncidentKind.WATCH_VERDICT.value, at=100.0, verdict="watch")
        insert_incident(db, kind=IncidentKind.WATCH_VERDICT.value, at=999_000.0, verdict="missing")
        collector = MetricsCollector(profile, now=lambda: 1_000_000.0)
        nowatch = collector.collect(days=7)["quality"]["nowatch"]
        assert nowatch["total"] == 1
        assert nowatch["missing"] == 1

    def test_verdict_impossible_when_no_record_at_all(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1")
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        nowatch = collector.collect(days=7)["quality"]["nowatch"]
        assert nowatch["total"] == 0
        assert nowatch["decided_pct"] is None
        assert nowatch["missing_pct"] is None
        assert nowatch["tracked_since"] is None

    def test_skips_rows_with_a_corrupted_verdict_value(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_incident(db, kind=IncidentKind.WATCH_VERDICT.value, at=1_000.0, verdict="watch")
        insert_incident(db, kind=IncidentKind.WATCH_VERDICT.value, at=1_001.0, verdict="garbage")
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        nowatch = collector.collect(days=7)["quality"]["nowatch"]
        assert nowatch["watch"] == 1
        assert nowatch["total"] == 1

    def test_verdict_aggregation_does_not_pollute_incident_counts(self, tmp_path: Path) -> None:
        """watch_verdict is baseline traffic left on every publish, not an incident."""
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1")
        insert_incident(db, kind=IncidentKind.WATCH_VERDICT.value, at=1_001.0, verdict="missing")
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        result = collector.collect(days=7)
        reliability = result["reliability"]
        assert all(i.get("kind") != IncidentKind.WATCH_VERDICT.value
                   for i in reliability.get("incidents", []))


class TestIncidentCountByKind:
    def test_counts_each_category_separately(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1")
        insert_incident(db, kind=IncidentKind.LATE_ADDENDUM, at=1_001.0, ok=True, added_chars=10)
        insert_incident(db, kind=IncidentKind.WRONG_ADDRESSEE, at=1_002.0, wrong_target="U9")
        insert_incident(db, kind=IncidentKind.WRONG_ADDRESSEE, at=1_003.0, wrong_target="U9")
        insert_incident(db, kind=IncidentKind.SPLIT_BROKEN, at=1_004.0)
        insert_incident(db, kind=IncidentKind.POST_FAILED, at=1_005.0)
        insert_incident(db, kind=IncidentKind.REWRITE_LOSS, at=1_006.0)
        insert_incident(db, kind=IncidentKind.SILENT, at=1_007.0)
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        quality = collector.collect(days=7)["quality"]
        assert quality["late_addendum"] == 1
        assert quality["wrong_addressee"] == 2
        assert quality["split_broken"] == 1
        assert quality["post_failed"] == 1
        assert quality["rewrites"] == 1
        assert quality["silent"] == 1

    def test_also_counts_tool_names_not_in_the_table(self, tmp_path: Path) -> None:
        """Only signal that progress display is falling back to the default label."""
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1")
        insert_incident(db, kind=IncidentKind.PROGRESS_UNKNOWN_TOOL, at=1_001.0, tool="새도구")
        insert_incident(db, kind=IncidentKind.PROGRESS_UNKNOWN_TOOL, at=1_002.0, tool="또새도구")
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        quality = collector.collect(days=7)["quality"]
        assert quality["progress_unknown_tool"] == 2
        # A zero count has to be told apart from "not instrumented yet".
        assert quality["tracked_since"]["progress_unknown_tool"] is not None

    def test_counts_block_resplit_too(self, tmp_path: Path) -> None:
        """Only signal of how far local block estimation misses; more resplits mean worse estimates."""
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1")
        insert_incident(db, kind=IncidentKind.BLOCKS_RESPLIT, at=1_001.0, pieces=2)
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        quality = collector.collect(days=7)["quality"]
        assert quality["blocks_resplit"] == 1
        assert quality["tracked_since"]["blocks_resplit"] is not None

    def test_baseline_record_does_not_count_as_incident(self, tmp_path: Path) -> None:
        """capability is logged on every engine run, so excluding only REQUEST counts normal traffic as incidents."""
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1")
        insert_incident(db, kind=IncidentKind.CAPABILITY, at=1_001.0, engine="claude")
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        result = collector.collect(days=7)
        assert result["reliability"]["incidents"] == []
        assert "capability" not in result["quality"]

    def test_silence_ratio_is_against_all_requests(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1")
        insert_request(db, at=1_001.0, channel="C1")
        insert_request(db, at=1_002.0, channel="C1")
        insert_request(db, at=1_003.0, channel="C1")
        insert_incident(db, kind=IncidentKind.SILENT, at=1_004.0)
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        quality = collector.collect(days=7)["quality"]
        assert quality["silent"] == 1
        assert quality["silent_pct"] == 25.0

    def test_events_outside_the_window_are_not_counted(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1")
        old_cutoff = 1_000.0 - 8 * 86400
        insert_incident(db, kind=IncidentKind.LATE_ADDENDUM, at=old_cutoff, ok=True)
        collector = MetricsCollector(profile, now=lambda: 1_000.0)
        quality = collector.collect(days=7)["quality"]
        assert quality["late_addendum"] == 0

    def test_category_never_recorded_yet_is_distinguished(self, tmp_path: Path) -> None:
        """A real zero and "never instrumented" are told apart by whether tracked_since exists."""
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1")
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        quality = collector.collect(days=7)["quality"]
        assert quality["tracked_since"]["late_addendum"] is None

    def test_considered_instrumented_from_the_moment_it_is_recorded_even_once(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1")
        insert_incident(db, kind=IncidentKind.LATE_ADDENDUM, at=1_050.0, ok=True)
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        quality = collector.collect(days=7)["quality"]
        assert quality["tracked_since"]["late_addendum"] is not None

    def test_incident_category_is_also_tallied_into_reliability_incident_type(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1")
        insert_incident(db, kind=IncidentKind.POST_FAILED, at=1_001.0)
        insert_incident(db, kind=IncidentKind.POST_FAILED, at=1_002.0)
        insert_incident(db, kind=IncidentKind.WRONG_ADDRESSEE, at=1_003.0)
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        reliability = collector.collect(days=7)["reliability"]
        by_kind = {row["kind"]: row["count"] for row in reliability["incidents"]}
        assert by_kind["post_failed"] == 2
        assert by_kind["wrong_addressee"] == 1
        assert "request" not in by_kind

    def test_reliability_incident_type_is_empty_list_if_no_incident(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1")
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        reliability = collector.collect(days=7)["reliability"]
        assert reliability["incidents"] == []

    def test_record_with_blank_kind_is_treated_as_request(self, tmp_path: Path) -> None:
        """record() always fills kind, so this default only guards hand-edited or corrupted rows."""
        profile = make_profile(tmp_path)
        db = open_db(profile)
        db.connect().execute(
            "INSERT INTO audit (at, kind, channel, thread_ts, payload) VALUES (?, ?, ?, ?, ?)",
            (1_000.0, "", "C1", "1.1", json.dumps({
                "message_ts": "1.1", "session_id": "sid", "resumed": False,
                "model": "model-x", "effort": "medium", "elapsed": 1.0, "ok": True,
            })),
        )
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        result = collector.collect(days=7)
        assert result["reliability"]["total"] == 1


class TestUsageStatus:
    def test_emits_count_per_channel_model_effort(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1", model="claude-x", effort="high")
        insert_request(db, at=1_001.0, channel="C1", model="claude-x", effort="high")
        insert_request(db, at=1_002.0, channel="C2", model="claude-y", effort="low")
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        usage = collector.collect(days=7)["usage"]
        by_channel = {row["channel"]: row["count"] for row in usage["by_channel"]}
        assert by_channel == {"C1": 2, "C2": 1}
        by_model = {row["model"]: row["count"] for row in usage["by_model"]}
        assert by_model == {"claude-x": 2, "claude-y": 1}

    def test_sums_tokens(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1", usage={
            "input_tokens": 10, "output_tokens": 5,
            "cache_creation_tokens": 2, "cache_read_tokens": 3,
        })
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        usage = collector.collect(days=7)["usage"]
        assert usage["tokens"] == {
            "input": 10, "output": 5, "cache_write": 2, "cache_read": 3, "total": 20,
        }
        assert usage["tokens_sample"] == 1

    def test_usage_without_measurement_is_excluded_from_sample(self, tmp_path: Path) -> None:
        """Failed responses still log usage with every field unavailable; keeping them only dilutes the average."""
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1", usage={
            "input_tokens": 10, "output_tokens": 5,
            "cache_creation_tokens": 2, "cache_read_tokens": 3,
            "unavailable": [],
        })
        insert_request(db, at=1_001.0, channel="C1", ok=False, usage={
            "input_tokens": 0, "output_tokens": 0,
            "cache_creation_tokens": 0, "cache_read_tokens": 0,
            "unavailable": sorted(USAGE_FIELDS),
        })
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        usage = collector.collect(days=7)["usage"]
        assert usage["tokens_sample"] == 1
        assert usage["tokens"]["total"] == 20

    def test_partially_measured_usage_stays_in_sample(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1", usage={
            "input_tokens": 7, "output_tokens": 0,
            "cache_creation_tokens": 0, "cache_read_tokens": 0,
            "unavailable": ["cache_creation_tokens", "cache_read_tokens"],
        })
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        usage = collector.collect(days=7)["usage"]
        assert usage["tokens_sample"] == 1
        assert usage["tokens"]["input"] == 7

    def test_old_record_without_unavailable_key_is_counted_as_is(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1", usage={
            "input_tokens": 0, "output_tokens": 0,
            "cache_creation_tokens": 0, "cache_read_tokens": 0,
        })
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        usage = collector.collect(days=7)["usage"]
        assert usage["tokens_sample"] == 1

    def test_by_user_is_empty_without_user_identifier(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1")
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        usage = collector.collect(days=7)["usage"]
        assert usage["by_user"] == []
        assert usage["cost_total_usd"] is None
        assert usage["turns_median"] is None
        assert usage["tracked_since"] == {"by_user": None, "turns_median": None}

    def test_tallied_as_count_if_user_field_is_recorded(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1", user="U1")
        insert_request(db, at=1_010.0, channel="C1", user="U1")
        insert_request(db, at=1_020.0, channel="C1", user="U2")
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        usage = collector.collect(days=7)["usage"]
        by_user = {row["user"]: row["count"] for row in usage["by_user"]}
        assert by_user == {"U1": 2, "U2": 1}
        assert usage["user_count"] == 2
        assert usage["tracked_since"]["by_user"] == metrics_module._kst(1_000.0)

    def test_dropped_from_ledger_if_user_field_is_empty_string(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1", user="")
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        usage = collector.collect(days=7)["usage"]
        assert usage["by_user"] == []
        assert usage["user_count"] == 0
        # The field is being recorded, so a start time exists even with no rows.
        assert usage["tracked_since"]["by_user"] == metrics_module._kst(1_000.0)

    def test_median_emitted_when_turn_count_is_recorded(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1", turns=1)
        insert_request(db, at=1_010.0, channel="C1", turns=3)
        insert_request(db, at=1_020.0, channel="C1", turns=5)
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        usage = collector.collect(days=7)["usage"]
        assert usage["turns_median"] == 3
        assert usage["tracked_since"]["turns_median"] == metrics_module._kst(1_000.0)

    def test_unknown_turn_count_is_dropped_from_median_calculation(self, tmp_path: Path) -> None:
        """Engines like codex report no turn count, so turns stays null and is excluded, not counted as 0."""
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1", turns=None)
        insert_request(db, at=1_010.0, channel="C1", turns=4)
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        usage = collector.collect(days=7)["usage"]
        assert usage["turns_median"] == 4
        assert usage["tracked_since"]["turns_median"] == metrics_module._kst(1_000.0)

    def test_leaves_not_applicable_once_the_field_starts_being_recorded(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1", user="U1", turns=2)
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        result = collector.collect(days=7)
        not_applicable = result["bot"]["not_applicable"]
        assert "usage.by_user" not in not_applicable
        assert "usage.turns_median" not in not_applicable
        # Cost stays unavailable: unit prices are deliberately not in the code.
        assert "usage.cost_total_usd" in not_applicable

    def test_collects_unregistered_channels(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C9")
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        usage = collector.collect(days=7)["usage"]
        assert "C9" in usage["unlisted_channels"]


class TestFollowUpQuestion:
    def test_separates_single_shot_and_multiple_requests_per_thread(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1", thread_ts="1.1")
        insert_request(db, at=1_001.0, channel="C1", thread_ts="1.1")
        insert_request(db, at=1_002.0, channel="C1", thread_ts="1.2")
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        followup = collector.collect(days=7)["followup"]
        assert followup["threads"] == 2
        assert followup["single_turn"] == 1
        assert followup["multi_turn"] == 1
        assert followup["same_user_repeat"] is None


class TestQueueWaitTime:
    def test_computes_quantiles_of_measured_values(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1", queue_wait_sec=2.0)
        insert_request(db, at=1_001.0, channel="C1", queue_wait_sec=8.0)
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        queue_wait = collector.collect(days=7)["queue_wait"]
        assert queue_wait["count"] == 2
        assert queue_wait["median_sec"] == 8.0
        assert queue_wait["approximate"] is False

    def test_with_only_requests_that_had_no_standby_it_is_0_count_not_unjudgeable(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C1", queue_wait_sec=None)
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        queue_wait = collector.collect(days=7)["queue_wait"]
        assert queue_wait["count"] == 0
        assert queue_wait["median_sec"] is None


class TestPerChannelRow:
    def test_contains_both_the_registered_channels_and_the_channels_in_the_audit_record(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        registry = ChannelRegistry(profile.paths.channels)
        registry.update("C1", {"name": "일번 채널"})
        db = open_db(profile)
        insert_request(db, at=1_000.0, channel="C9")
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        rows = {r["channel"]: r for r in collector.collect(days=7)["channels"]}
        assert rows["C1"]["listed"] is True
        assert rows["C1"]["name"] == "일번 채널"
        assert (rows["C9"]["listed"], rows["C9"]["answer_unaddressed"]) == (False, True)

    def test_advisor_channel_shows_executor_model(self, tmp_path: Path) -> None:
        """Advisor channels run every request on the executor model, so showing the channel model would mislead."""
        profile = make_profile(tmp_path)
        registry = ChannelRegistry(profile.paths.channels)
        registry.update("C1", {"name": "조언방", "model": "m-ch",
                               "advisor": {"executor": "m-exec"}})
        registry.update("C2", {"name": "빈조언", "advisor": {}})
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        rows = {r["channel"]: r for r in collector.collect(days=7)["channels"]}
        assert rows["C1"]["model"] == "m-exec"
        assert rows["C1"]["model_inherited"] is False
        assert rows["C2"]["model"] == profile.primary_engine.model
        assert rows["C2"]["model_inherited"] is True

    def test_bot_info_yields_postmortem_model_not_owner_model(self, tmp_path: Path) -> None:
        """model_owner is only the postmortem default, not the model owner conversations run on."""
        profile = make_profile(tmp_path)
        bot = MetricsCollector(profile, now=lambda: 1_100.0).collect(days=7)["bot"]
        assert "owner_model" not in bot
        assert bot["postmortem_model"] == "model-owner"

    def test_the_waiting_line_count_is_read_from_the_jobs_table(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_job(db, channel="C1", status=JobStatus.QUEUED.value, message_ts="1.1")
        insert_job(db, channel="C1", status=JobStatus.QUEUED.value, message_ts="1.2")
        insert_job(db, channel="C1", status=JobStatus.RUNNING.value, message_ts="1.3")
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        rows = {r["channel"]: r for r in collector.collect(days=7)["channels"]}
        assert rows["C1"]["queued"] == 2

    def test_counts_only_sessions_within_ttl_as_alive(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        now = 1_000_000.0
        # inside THREAD_TTL
        insert_session(db, scope="thread", key="C1:1.1", session_id="s1",
                        updated_at=now - 3600)
        # past THREAD_TTL, so dead
        insert_session(db, scope="thread", key="C1:1.2", session_id="s2",
                        updated_at=now - 2 * 86400)
        insert_request(db, at=now - 100, channel="C1", thread_ts="1.1")
        insert_request(db, at=now - 200, channel="C1", thread_ts="1.2")
        collector = MetricsCollector(profile, now=lambda: now)
        rows = {r["channel"]: r for r in collector.collect(days=7)["channels"]}
        assert rows["C1"]["live_sessions"] == 1

    def test_channel_scope_session_key_is_the_channel(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        now = 1_000_000.0
        insert_session(db, scope="channel", key="C1", session_id="s1", updated_at=now - 10)
        collector = MetricsCollector(profile, now=lambda: now)
        rows = {r["channel"]: r for r in collector.collect(days=7)["channels"]}
        assert rows["C1"]["live_sessions"] == 1


class TestSessionTotals:
    def test_counts_all_sessions_regardless_of_ttl(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        now = 1_000_000.0
        insert_session(db, scope="thread", key="C1:1.1", session_id="s1",
                        updated_at=now - 100)
        insert_session(db, scope="thread", key="C1:1.2", session_id="s2",
                        updated_at=now - 30 * 86400)
        collector = MetricsCollector(profile, now=lambda: now)
        assert collector.collect(days=7)["session_total"] == 2


class TestUsageBlock:
    def test_codex_bot_cannot_emit_usage_block(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path, engine="codex")
        collector = MetricsCollector(profile, now=lambda: 1_000.0)
        usage_block = collector.collect(days=7)["usage_block"]
        assert usage_block["available"] is False

    def test_gemini_bot_also_cannot_emit_usage_block(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """ccusage reads Claude session logs, so a Gemini bot would report this machine's Claude usage as its own."""
        binary = tmp_path / "ccusage"
        binary.write_text("", encoding="utf-8")
        monkeypatch.setattr(metrics_module, "CCUSAGE_BIN", str(binary))
        profile = make_profile(tmp_path, engine="gemini")
        collector = MetricsCollector(profile, now=lambda: 1_000.0)
        usage_block = collector.collect(days=7)["usage_block"]
        assert usage_block["available"] is False
        assert usage_block["kind"] != "ccusage_block"

    def test_engine_unable_to_report_usage_gets_not_applicable_mark(self, tmp_path: Path) -> None:
        for engine in ("codex", "gemini"):
            profile = make_profile(tmp_path, engine=engine)
            collector = MetricsCollector(profile, now=lambda: 1_000.0)
            display_mark = collector.collect(days=7)["bot"]["not_applicable"]
            assert "usage_block" in display_mark, f"{engine} 에 표시가 없다"

    def test_claude_bot_has_no_not_applicable_mark(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path, engine="claude")
        collector = MetricsCollector(profile, now=lambda: 1_000.0)
        assert "usage_block" not in collector.collect(days=7)["bot"]["not_applicable"]

    def test_also_reads_the_declaration_of_an_engine_the_plugin_registered(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Plugin engines declare capability too; reading only the built-in list marks them all unknown."""
        module = "fake_metrics_engine_plugin"
        (tmp_path / f"{module}.py").write_text(
            "from slack_cli_agent.engine.claude import ClaudeEngine\n"
            "from slack_cli_agent.plugin.base import BotPlugin\n\n"
            "class 내엔진(ClaudeEngine):\n"
            "    name = 'mine'\n"
            "    ccusage_reports_consumption = True\n\n"
            "class Plugin(BotPlugin):\n"
            "    name = 'mineplug'\n"
            "    def engines(self):\n        return (내엔진,)\n",
            encoding="utf-8",
        )
        monkeypatch.syspath_prepend(str(tmp_path))
        sys.modules.pop(module, None)
        profile = Profile.from_dict({
            "name": "example",
            "primary_engine": {"type": "mine", "binary": "bin", "model": "model-x"},
            "state_dir": str(tmp_path / "bot"),
            "owner_user_id": "U1",
            "troubleshoot_channel": "C1",
            "plugins": [module],
        })
        collector = MetricsCollector(profile, now=lambda: 1_000.0)
        result = collector.collect(days=7)
        assert result["usage_block"]["kind"] != "engine_not_covered"
        assert "usage_block" not in result["bot"]["not_applicable"]

    def test_metrics_come_out_even_if_the_plugin_breaks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """One raising plugin must degrade to unknown engine instead of failing the whole status lookup."""
        module = "fake_metrics_broken_plugin"
        (tmp_path / f"{module}.py").write_text(
            "from slack_cli_agent.plugin.base import BotPlugin\n\n"
            "class Plugin(BotPlugin):\n"
            "    name = 'broken'\n"
            "    def engines(self):\n        raise RuntimeError('고장')\n",
            encoding="utf-8",
        )
        monkeypatch.syspath_prepend(str(tmp_path))
        sys.modules.pop(module, None)
        profile = Profile.from_dict({
            "name": "example",
            "primary_engine": {"type": "claude", "binary": "bin", "model": "model-x"},
            "state_dir": str(tmp_path / "bot"),
            "owner_user_id": "U1",
            "troubleshoot_channel": "C1",
            "plugins": [module],
        })
        result = MetricsCollector(profile, now=lambda: 1_000.0).collect(days=7)
        assert "usage_block" in result

    def test_loads_the_plugin_only_once_per_collection(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Declarations are read in two places; rebuilding the plugin each time repeats constructor side effects."""
        module = "fake_metrics_counting_plugin"
        (tmp_path / f"{module}.py").write_text(
            "from slack_cli_agent.plugin.base import BotPlugin\n\n"
            "call = []\n\n"
            "class Plugin(BotPlugin):\n"
            "    name = 'counting'\n"
            "    def engines(self):\n        call.append(1)\n        return ()\n",
            encoding="utf-8",
        )
        monkeypatch.syspath_prepend(str(tmp_path))
        sys.modules.pop(module, None)
        profile = Profile.from_dict({
            "name": "example",
            "primary_engine": {"type": "claude", "binary": "bin", "model": "model-x"},
            "state_dir": str(tmp_path / "bot"),
            "owner_user_id": "U1",
            "troubleshoot_channel": "C1",
            "plugins": [module],
        })
        MetricsCollector(profile, now=lambda: 1_000.0).collect(days=7)
        assert len(importlib.import_module(module).call) == 1

    def test_missing_ccusage_executable_is_unavailable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(metrics_module, "CCUSAGE_BIN", str(tmp_path / "없음"))
        profile = make_profile(tmp_path, engine="claude")
        collector = MetricsCollector(profile, now=lambda: 1_000.0)
        usage_block = collector.collect(days=7)["usage_block"]
        assert usage_block["available"] is False

    def test_ccusage_result_present_carries_cost(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        binary = tmp_path / "ccusage"
        binary.write_text("", encoding="utf-8")
        monkeypatch.setattr(metrics_module, "CCUSAGE_BIN", str(binary))

        class FakeCompleted:
            returncode = 0
            stdout = json.dumps({
                "blocks": [{
                    "isActive": True,
                    "startTime": "2024-01-01T00:00:00Z",
                    "endTime": "2024-01-01T05:00:00Z",
                    "costUSD": 1.23,
                    "burnRate": {"costPerHour": 0.5},
                    "projection": {"totalCost": 2.0},
                    "totalTokens": 100,
                    "tokenCounts": {"cacheReadInputTokens": 10, "outputTokens": 20},
                    "entries": 3,
                    "models": ["claude-x"],
                }],
            })

        def fake_run(*args: object, **kwargs: object) -> FakeCompleted:
            return FakeCompleted()

        monkeypatch.setattr(subprocess, "run", fake_run)
        profile = make_profile(tmp_path, engine="claude")
        collector = MetricsCollector(profile, now=lambda: 1_000.0)
        usage_block = collector.collect(days=7)["usage_block"]
        assert usage_block["available"] is True
        assert usage_block["cost_usd"] == 1.23
        assert usage_block["kind"] == "ccusage_block"


class TestEmptyRepository:
    def test_missing_db_gives_zero_count_not_exception(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        collector = MetricsCollector(profile, now=lambda: 1_000.0)
        result = collector.collect(days=7)
        assert result["session_total"] == 0
        assert result["responsiveness"]["count"] == 0
        assert result["reliability"]["total"] == 0

    def test_skips_corrupted_db_payload(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        db.connect().execute(
            "INSERT INTO audit (at, kind, channel, thread_ts, payload)"
            " VALUES (?, ?, ?, ?, ?)",
            (1_000.0, REQUEST_KIND, "C1", "1.1", "이건 JSON이 아니다"),
        )
        collector = MetricsCollector(profile, now=lambda: 1_100.0)
        result = collector.collect(days=7)
        assert result["responsiveness"]["count"] == 0


class TestReasonsThatLeaveNoTrace:
    def test_not_applicable_reason_is_present_as_a_string(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        collector = MetricsCollector(profile, now=lambda: 1_000.0)
        result = collector.collect(days=7)
        bot = result["bot"]
        assert isinstance(bot, dict)
        not_applicable = bot["not_applicable"]
        assert isinstance(not_applicable, dict)
        assert not_applicable
        for reason in not_applicable.values():
            assert isinstance(reason, str) and reason


class TestConnectionCleanup:
    """Unclosed connections once piled up under console polling until the console stopped responding."""

    def test_closes_connection_when_collect_ends(self, tmp_path: Path, monkeypatch) -> None:
        opened: list[object] = []
        closed: list[object] = []

        real_close = Database.close

        def spy_close(self: object) -> None:
            closed.append(self)
            real_close(self)  # type: ignore[arg-type]

        real_init = Database.__init__

        def spy_init(self: object, path: Path) -> None:
            opened.append(self)
            real_init(self, path)  # type: ignore[arg-type]

        monkeypatch.setattr(Database, "__init__", spy_init)
        monkeypatch.setattr(Database, "close", spy_close)

        MetricsCollector(make_profile(tmp_path), now=lambda: 1_000.0).collect(days=7)

        assert opened, "collect 가 DB 를 열지 않았다"
        assert closed == opened, "연 만큼 닫지 않았다"


class TestCorrectionKnowledgeTwoSlots:
    """Corrections accumulate in the learned directory too, so counting only the hand-written one undercounts."""

    def test_adds_the_items_of_the_two_slots(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        for directory, text in (
            (profile.paths.knowledge, "- 옛 정정\n"),
            (profile.paths.learned, "- 새 정정\n- 또 하나\n"),
        ):
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "_corrections.md").write_text(text, encoding="utf-8")
        collector = MetricsCollector(profile, now=lambda: 1_000.0)
        assert collector.collect(days=7)["quality"]["corrections"] == 3

    def test_counts_even_with_only_a_learning_slot(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        profile.paths.learned.mkdir(parents=True, exist_ok=True)
        (profile.paths.learned / "_corrections.md").write_text("- 새 정정\n", encoding="utf-8")
        collector = MetricsCollector(profile, now=lambda: 1_000.0)
        assert collector.collect(days=7)["quality"]["corrections"] == 1


class TestPayloadVolumeAggregation:
    def _collect(self, tmp_path: Path, row: list[dict[str, Any]]) -> dict[str, Any]:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        for i, value in enumerate(row):
            insert_incident(db, kind="payload", at=900.0 + i, **value)
        return MetricsCollector(profile, now=lambda: 1_000.0).collect(days=7)["payload"]

    def _row(self, **covering: Any) -> dict[str, Any]:
        default: dict[str, Any] = {
            "engine": "codex", "request_id": "r1", "resume": False,
            "instruction_bytes": 100, "user_prompt_bytes": 10,
            "adapter_added_bytes": 5, "total_bytes": 115,
            "instruction_transport": "native_system",
            "instruction_replayed_on_resume": False,
        }
        default.update(covering)
        return default

    def test_count_is_0_without_record(self, tmp_path: Path) -> None:
        assert self._collect(tmp_path, [])["count"] == 0

    def test_counts_per_engine(self, tmp_path: Path) -> None:
        result = self._collect(tmp_path, [
            self._row(engine="codex"), self._row(engine="codex"), self._row(engine="gemini"),
        ])
        assert result["by_engine"] == {"codex": 2, "gemini": 1}

    def test_resent_turns_are_counted_separately(self, tmp_path: Path) -> None:
        result = self._collect(tmp_path, [
            self._row(resume=True, instruction_replayed_on_resume=True),
            self._row(resume=True, instruction_replayed_on_resume=True),
            self._row(resume=False),
        ])
        assert result["replayed_count"] == 2

    def test_the_median_and_maximum_of_guideline_bytes_are_reported(self, tmp_path: Path) -> None:
        result = self._collect(tmp_path, [
            self._row(instruction_bytes=100), self._row(instruction_bytes=300),
            self._row(instruction_bytes=200),
        ])
        assert result["instruction_bytes_median"] == 200
        assert result["instruction_bytes_max"] == 300

    def test_resend_byte_total_is_reported(self, tmp_path: Path) -> None:
        result = self._collect(tmp_path, [
            self._row(instruction_bytes=100, instruction_replayed_on_resume=True),
            self._row(instruction_bytes=250, instruction_replayed_on_resume=True),
            self._row(instruction_bytes=999),
        ])
        assert result["replayed_instruction_bytes_total"] == 350

    def test_transfer_volume_is_not_counted_as_an_incident(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        insert_incident(open_db(profile), kind="payload", at=900.0, **self._row())
        result = MetricsCollector(profile, now=lambda: 1_000.0).collect(days=7)
        assert "payload" not in result["reliability"].get("incident_counts", {})


class TestAggregationHoldsEvenWithBrokenPayloadRow:
    """Audit rows accept unusable values; dying on one of them would keep the whole console from loading."""

    def _collect(self, tmp_path: Path, row: list[dict[str, Any]]) -> dict[str, Any]:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        for i, value in enumerate(row):
            insert_incident(db, kind="payload", at=900.0 + i, **value)
        return MetricsCollector(profile, now=lambda: 1_000.0).collect(days=7)["payload"]

    def _row(self, **covering: Any) -> dict[str, Any]:
        default: dict[str, Any] = {
            "engine": "codex", "request_id": "r1", "resume": False,
            "instruction_bytes": 100, "user_prompt_bytes": 10,
            "adapter_added_bytes": 5, "total_bytes": 115,
            "instruction_transport": "native_system",
            "instruction_replayed_on_resume": False,
        }
        default.update(covering)
        return default

    def test_aggregation_holds_even_when_nan_enters(self, tmp_path: Path) -> None:
        result = self._collect(tmp_path, [
            self._row(instruction_bytes=float("nan"), instruction_replayed_on_resume=True),
            self._row(instruction_bytes=200),
        ])
        assert result["instruction_bytes_median"] == 200
        assert result["replayed_instruction_bytes_total"] == 0

    def test_negative_and_bool_are_not_counted_as_bytes(self, tmp_path: Path) -> None:
        result = self._collect(tmp_path, [
            self._row(instruction_bytes=-5), self._row(instruction_bytes=True),
            self._row(instruction_bytes=200),
        ])
        assert result["instruction_bytes_max"] == 200
        assert result["sample_count"] == 1

    def test_it_does_not_count_string_bytes(self, tmp_path: Path) -> None:
        result = self._collect(tmp_path, [self._row(instruction_bytes="100", total_bytes="115")])
        assert result["sample_count"] == 0
        assert result["instruction_bytes_median"] is None
        assert result["total_bytes_median"] is None

    def test_distinguishes_no_valid_sample_from_no_record(self, tmp_path: Path) -> None:
        """Both leave the median empty; only the record count tells them apart."""
        result = self._collect(tmp_path, [self._row(instruction_bytes=None)])
        assert result["count"] == 1
        assert result["sample_count"] == 0

    def test_non_string_engine_name_is_counted_as_blank(self, tmp_path: Path) -> None:
        result = self._collect(tmp_path, [self._row(engine=["codex"]), self._row(engine="codex")])
        assert result["by_engine"] == {"": 1, "codex": 1}

    def test_a_resumption_turn_with_blank_guideline_is_not_counted_as_a_resend(self, tmp_path: Path) -> None:
        """The review path resumes with an empty instruction, so counting that turn adds a replay with no bytes."""
        result = self._collect(tmp_path, [
            self._row(instruction_bytes=0, instruction_replayed_on_resume=True),
            self._row(instruction_bytes=100, instruction_replayed_on_resume=True),
        ])
        assert result["replayed_count"] == 1
        assert result["replayed_instruction_bytes_total"] == 100


class TestPerModelCost:
    @staticmethod
    def _table(sonnet: tuple[int, float], opus: tuple[int, float]) -> dict[str, object]:
        def row(out: int, cost: float) -> dict[str, object]:
            return {"input_tokens": 1, "output_tokens": out, "cache_creation_tokens": 0,
                    "cache_read_tokens": 0, "cost_usd": cost}
        return {"claude-sonnet-5-5": row(*sonnet), "claude-opus-5-5": row(*opus)}

    def _insert(self, db: Database, at: float, kind: str, table: dict[str, object],
                session: str = "sid") -> None:
        insert_incident(db, kind=kind, at=at, channel="C1",
                        session_id=session, model_usage=table)

    def test_sums_requests_and_checks_per_model(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        now = 1_800_000_000.0
        self._insert(db, now - 300, REQUEST_KIND, self._table((100, 0.1), (50, 0.5)))
        self._insert(db, now - 200, REQUEST_KIND, self._table((160, 0.16), (90, 0.9)))
        self._insert(db, now - 100, "review", self._table((0, 0.0), (40, 0.4)), session="rv")
        db.close()

        result = MetricsCollector(profile, now=lambda: now).collect(days=7)
        usage = result["usage"]
        by = {m["model"]: m for m in usage["by_model_usage"]}
        assert by["claude-sonnet-5-5"]["output_tokens"] == 160
        assert by["claude-opus-5-5"]["output_tokens"] == 130
        assert by["claude-opus-5-5"]["cost_usd"] == pytest.approx(1.3)
        assert usage["cost_total_usd"] == pytest.approx(1.46)
        assert usage["cost_by_kind"] == {"request": pytest.approx(1.06), "review": pytest.approx(0.4)}
        assert "usage.cost_total_usd" not in result["bot"]["not_applicable"]

    def test_subtracting_rows_before_the_window_counts_only_the_share_inside(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        now = 1_800_000_000.0
        self._insert(db, now - 10 * 86400, REQUEST_KIND, self._table((100, 1.0), (0, 0.0)))
        self._insert(db, now - 100, REQUEST_KIND, self._table((130, 1.3), (0, 0.0)))
        db.close()

        usage = MetricsCollector(profile, now=lambda: now).collect(days=7)["usage"]
        assert usage["cost_total_usd"] == pytest.approx(0.3)

    def test_without_a_per_model_record_the_cost_is_unmeasured(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        db = open_db(profile)
        insert_request(db, at=900.0, channel="C1")
        db.close()

        result = MetricsCollector(profile, now=lambda: 1_000.0).collect(days=7)
        assert result["usage"]["cost_total_usd"] is None
        assert result["usage"]["by_model_usage"] == []
        assert "usage.cost_total_usd" in result["bot"]["not_applicable"]
