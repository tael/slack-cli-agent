"""Claim files that pick the one poster of a request's first ack."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from slack_cli_agent.core.ack_claims import CLOSED_OWNER, HAIKU_OWNER, WORKER_OWNER, AckClaims


def _claims(tmp_path: Path, **kwargs: Any) -> AckClaims:
    return AckClaims(tmp_path / "claims", **kwargs)


class TestRequestClaim:
    def test_only_the_first_of_two_instances_on_one_directory_wins(self, tmp_path: Path) -> None:
        first = _claims(tmp_path).for_request("C1", "1.5")
        second = _claims(tmp_path).for_request("C1", "1.5")
        assert first.claim(HAIKU_OWNER) is True
        assert second.claim(WORKER_OWNER) is False
        assert second.read()["owner"] == HAIKU_OWNER

    def test_another_request_has_its_own_file(self, tmp_path: Path) -> None:
        claims = _claims(tmp_path)
        assert claims.for_request("C1", "1.5").claim(HAIKU_OWNER)
        assert claims.for_request("C1", "1.6").claim(HAIKU_OWNER)
        assert claims.for_request("C2", "1.5").claim(HAIKU_OWNER)

    def test_unsafe_characters_stay_inside_the_directory(self, tmp_path: Path) -> None:
        claims = _claims(tmp_path)
        assert claims.for_request("../x", "1/2").claim(HAIKU_OWNER)
        assert [p.parent for p in (tmp_path / "claims").iterdir()] == [tmp_path / "claims"]

    def test_the_posted_record_replaces_the_claim(self, tmp_path: Path) -> None:
        request = _claims(tmp_path).for_request("C1", "1.5")
        request.claim(HAIKU_OWNER)
        request.record_posted(owner=HAIKU_OWNER, source="haiku", posted_at=7.0, message_ts=["9.1"])
        record = request.read()
        assert record["state"] == "posted" and record["message_ts"] == ["9.1"] and record["posted_at"] == 7.0

    def test_a_closed_claim_reads_as_closed_and_blocks_later_claims(self, tmp_path: Path) -> None:
        request = _claims(tmp_path).for_request("C1", "1.5")
        assert request.claim(CLOSED_OWNER)
        assert request.read()["state"] == "closed"
        assert request.claim(HAIKU_OWNER) is False

    def test_an_empty_file_reads_as_no_record(self, tmp_path: Path) -> None:
        request = _claims(tmp_path).for_request("C1", "1.5")
        request.claim(HAIKU_OWNER)
        next((tmp_path / "claims").glob("*.json")).write_text("", encoding="utf-8")
        assert request.read() == {}

    def test_wait_returns_the_record_once_it_is_written(self, tmp_path: Path) -> None:
        request = _claims(tmp_path).for_request("C1", "1.5")
        request.claim(HAIKU_OWNER)
        sleeps: list[float] = []

        def sleep(sec: float) -> None:
            sleeps.append(sec)
            request.record_posted(owner=HAIKU_OWNER, source="haiku", posted_at=1.0, message_ts=["9.1"])

        record = request.wait_posted(2.0, sleep=sleep)
        assert record is not None and record["message_ts"] == ["9.1"] and len(sleeps) == 1

    def test_wait_gives_up_after_the_timeout_or_on_a_failed_claimant(self, tmp_path: Path) -> None:
        request = _claims(tmp_path).for_request("C1", "1.5")
        request.claim(HAIKU_OWNER)
        assert request.wait_posted(0.1, poll_sec=0.05, sleep=lambda _s: None) is None
        request.record_failed(owner=HAIKU_OWNER, reason="post_failed")
        assert request.wait_posted(5.0, sleep=lambda _s: None) is None


class TestPrune:
    def test_removes_only_files_older_than_the_retention(self, tmp_path: Path) -> None:
        claims = _claims(tmp_path, now=lambda: 1_000_000.0, max_age_sec=100.0)
        claims.for_request("C1", "old").claim(HAIKU_OWNER)
        claims.for_request("C1", "new").claim(HAIKU_OWNER)
        old = tmp_path / "claims" / "C1-old.json"
        os.utime(old, (999_000.0, 999_000.0))
        os.utime(tmp_path / "claims" / "C1-new.json", (999_950.0, 999_950.0))
        assert claims.prune() == 1
        assert not old.exists() and (tmp_path / "claims" / "C1-new.json").exists()

    def test_runs_at_most_once_per_interval(self, tmp_path: Path) -> None:
        clock = [1_000_000.0]
        claims = _claims(tmp_path, now=lambda: clock[0], max_age_sec=10.0, prune_every_sec=60.0)
        claims.for_request("C1", "a").claim(HAIKU_OWNER)
        os.utime(tmp_path / "claims" / "C1-a.json", (1.0, 1.0))
        assert claims.prune() == 1
        claims.for_request("C1", "b").claim(HAIKU_OWNER)
        os.utime(tmp_path / "claims" / "C1-b.json", (1.0, 1.0))
        clock[0] += 30
        assert claims.prune() == 0
        clock[0] += 31
        assert claims.prune() == 1
