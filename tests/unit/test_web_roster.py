"""Bot roster: a one-line status for every bot.

The console selector uses it; the metrics collector sees only one bot, so
reusing its response would list a single bot.
"""

from __future__ import annotations

import json
from pathlib import Path

from slack_cli_agent.web.roster import BotRoster

NOW = 1_000_000.0


def write_profile(base: Path, name: str, state: Path, *, engine: str = "claude") -> None:
    base.mkdir(parents=True, exist_ok=True)
    (base / f"{name}.json").write_text(
        json.dumps(
            {
                "name": name,
                "display_name": f"{name} 표시명",
                "primary_engine": {"type": engine, "binary": "python3", "model": "m"},
                "owner_user_id": "U1",
                "troubleshoot_channel": "C1",
                "state_dir": str(state),
            }
        ),
        encoding="utf-8",
    )


def write_snapshot(state: Path, **fields: object) -> None:
    state.mkdir(parents=True, exist_ok=True)
    (state / "state.json").write_text(json.dumps(fields), encoding="utf-8")


class TestRoster:
    def test_emits_every_bot_in_search_path(self, tmp_path: Path) -> None:
        base = tmp_path / "profiles"
        write_profile(base, "asuka", tmp_path / "a", engine="codex")
        write_profile(base, "rei", tmp_path / "r", engine="gemini")

        rows = BotRoster([base], now=lambda: NOW).rows()

        assert [r["name"] for r in rows] == ["asuka", "rei"]
        assert [r["engine"] for r in rows] == ["codex", "gemini"]

    def test_sample_profile_is_not_emitted(self, tmp_path: Path) -> None:
        base = tmp_path / "profiles"
        write_profile(base, "asuka", tmp_path / "a")
        (base / "example.example.json").write_text("{}", encoding="utf-8")

        assert [r["name"] for r in BotRoster([base], now=lambda: NOW).rows()] == ["asuka"]

    def test_recent_snapshot_is_reported_as_alive(self, tmp_path: Path) -> None:
        base = tmp_path / "profiles"
        state = tmp_path / "a"
        write_profile(base, "asuka", state)
        write_snapshot(state, written_at=NOW - 1, pid=42, inflight=2, queued_total=3)

        (row,) = BotRoster([base], now=lambda: NOW).rows()

        assert row["available"] is True
        assert row["pid"] == 42
        assert row["inflight"] == 2

    def test_a_snapshot_just_past_one_cycle_is_reported_as_still_alive(self, tmp_path: Path) -> None:
        """A bot writes a snapshot every health_interval_sec; a shorter threshold would show 'unknown' every cycle, so
        only two missed writes in a row count as abnormal.
        """
        base = tmp_path / "profiles"
        state = tmp_path / "a"
        write_profile(base, "asuka", state)
        write_snapshot(state, written_at=NOW - 35, pid=42)

        (row,) = BotRoster([base], now=lambda: NOW).rows()

        assert row["available"] is True

    def test_not_writing_for_over_two_cycles_reports_the_state_as_unknown(self, tmp_path: Path) -> None:
        base = tmp_path / "profiles"
        state = tmp_path / "a"
        write_profile(base, "asuka", state)
        write_snapshot(state, written_at=NOW - 200, pid=42)

        (row,) = BotRoster([base], now=lambda: NOW).rows()

        assert row["available"] is False
        assert "지났다" in str(row["reason"])

    def test_emits_the_rest_even_if_one_bots_profile_is_corrupted(self, tmp_path: Path) -> None:
        base = tmp_path / "profiles"
        write_profile(base, "rei", tmp_path / "r")
        (base / "asuka.json").write_text("{ 깨진 JSON", encoding="utf-8")

        rows = BotRoster([base], now=lambda: NOW).rows()

        assert [r["name"] for r in rows] == ["asuka", "rei"]
        assert rows[0]["available"] is False
        assert rows[1]["available"] is False
        assert "프로필을 읽지 못했다" in str(rows[0]["reason"])
