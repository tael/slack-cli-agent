import json
from typing import Any

import pytest

from slack_cli_agent.guard import lite, plan_start


@pytest.mark.parametrize(
    ("tools", "workers", "write", "elapsed", "expect"),
    [
        (2, 1, False, 60, None),
        (3, 1, False, 1, "도구 3회째 호출"),
        (1, 2, False, 1, "작업자 2번째 호출"),
        (1, 1, True, 1, "저장소 쓰기"),
        (1, 1, False, 60.1, "경과 60초 초과"),
    ],
)
def test_should_promote_boundaries(tools, workers, write, elapsed, expect):
    assert lite.should_promote(tools, workers, write, elapsed) == expect


def test_promote_sets_pending_and_reason():
    plan = {"type": "lite", "status": "ok", "branches": []}
    out = lite.promote(plan, "저장소 쓰기")
    assert out["type"] == "branch" and out["status"] == "pending" and out["lite_promoted"] == "저장소 쓰기"
    assert plan["type"] == "lite"
    assert lite.is_lite(plan) and not lite.is_lite(out) and not lite.is_lite(None)


def test_promote_state_rewrites_plan_file(tmp_path):
    transcript = str(tmp_path / "t.jsonl")
    (tmp_path / "t.jsonl.plan.json").write_text(json.dumps({"type": "lite", "status": "ok"}))
    assert (lite.promote_state(transcript, "x") or {})["status"] == "pending"
    saved = json.loads((tmp_path / "t.jsonl.plan.json").read_text())
    assert saved["lite_promoted"] == "x"
    assert lite.promote_state(transcript, "y") is None


def test_lite_open_default_false():
    assert lite.lite_open({}) is False
    assert lite.lite_open({lite.LITE_OPEN_ENV: "0"}) is False
    assert lite.lite_open({lite.LITE_OPEN_ENV: "1"}) is True


def test_shadow_stats_and_ready(tmp_path):
    path = tmp_path / "s.jsonl"
    for i in range(9):
        lite.shadow_record(f"t{i}", True, 1, 10.0 + i, path)
    lite.shadow_record("t9", True, 5, 90.0, path)
    lite.shadow_record("n1", False, 9, 5.0, path)
    assert lite.shadow_record("t0", True, 1, 1.0, path) is False
    stats = lite.shadow_stats(path)
    assert (stats["n_lite"], stats["matched"]) == (10, 9)
    assert stats["rate"] == pytest.approx(0.9)
    assert lite.ready_to_open(stats, min_n=10)
    assert not lite.ready_to_open(stats, min_n=11)
    assert not lite.ready_to_open({"n_lite": 10, "rate": 0.89}, min_n=10)
    assert lite.shadow_stats(tmp_path / "none.jsonl")["rate"] == 0.0


def test_counter_api(tmp_path, monkeypatch):
    monkeypatch.setenv(lite.STATE_DIR_ENV, str(tmp_path))
    assert lite.bump_count("t1", "tool") == 1
    assert lite.bump_count("t1", "tool") == 2
    assert lite.read_count("t1") == {"tool": 2, "worker": 0, "write": 0}


def _plan(kind="lite"):
    branch = {"goal": "조회", "source": "s", "depends_on": [], "delegate": "none", "returns": "r"}
    return {"type": kind, "branches": [branch]}


def test_valid_plan_allows_lite():
    assert (plan_start.valid_plan(_plan()) or {})["type"] == "lite"
    assert "lite" in plan_start.schema()["properties"]["type"]["enum"]
    two = _plan()
    two["branches"] = two["branches"] * 2
    assert (plan_start.valid_plan(two) or {})["count_note"] == "lite:2"
    assert "lite" in plan_start.planner_prompt()


@pytest.mark.parametrize("request_text", ["이 장애 원인 확인해줘", "1. 로그 보고 2. 알려줘", "PR 올려줘"])
def test_forbidden_demotes_even_when_open(request_text, monkeypatch):
    monkeypatch.setenv(lite.LITE_OPEN_ENV, "1")
    plan = _plan()
    record: dict[str, Any] = {}
    lite.settle_type(plan, record, request_text)
    assert plan["type"] == "branch" and record["lite_demoted"]


def test_shadow_mode_records_and_opens(monkeypatch):
    plan = _plan()
    record: dict[str, Any] = {}
    lite.settle_type(plan, record, "https://x.example/a 확인해줘")
    assert plan["type"] == "branch" and record == {"lite_shadow": True}
    plan = _plan()
    record = {}
    lite.settle_type(plan, record, "https://x.example/a 확인해줘", {lite.LITE_OPEN_ENV: "1"})
    assert plan["type"] == "lite" and record == {}


def test_cli_stats(tmp_path, capsys):
    path = tmp_path / "s.jsonl"
    lite.shadow_record("a", True, 1, 10.0, path)
    assert lite.main(["stats", "--path", str(path)]) == 0
    out = capsys.readouterr().out
    assert "n=1" in out and "matched=1" in out and "elapsed_p50=10.0" in out
