"""Counts recorded beside a give-up or left-pending finding."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from hook_support import run_hook

from slack_cli_agent.guard import finish_hook
from slack_cli_agent.guard.finish_evidence import end_class, turn_evidence
from slack_cli_agent.guard.finish_review import Finding
from slack_cli_agent.prompt.sections import OWNER_SELF_RESOLVE

DENIED = "PreToolUse:Bash hook error: 막음"


def _ask(prompt_id: str = "p1", at: int = 0) -> dict[str, Any]:
    return {
        "type": "user", "uuid": f"u{at}", "promptId": prompt_id, "timestamp": _at(at),
        "message": {"role": "user", "content": "확인해줘"},
    }


def _at(second: int) -> str:
    return f"2000-01-01T00:00:{second:02d}.000Z"


def _use(use_id: str, name: str = "Bash", at: int = 0, kind: str = "assistant") -> dict[str, Any]:
    return {
        "type": kind, "timestamp": _at(at),
        "message": {"content": [{"type": "tool_use", "id": use_id, "name": name, "input": {}}]},
    }


def _result(use_id: str, at: int = 0, *, error: bool = False, text: str = "ok",
            agent: str = "") -> dict[str, Any]:
    row: dict[str, Any] = {
        "type": "user", "timestamp": _at(at),
        "message": {"content": [
            {"type": "tool_result", "tool_use_id": use_id, "is_error": error, "content": text},
        ]},
    }
    if agent:
        row["toolUseResult"] = {"agentId": agent, "status": "completed"}
    return row


def _write(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def _worker(tmp_path: Path, agent: str, rows: list[dict[str, Any]]) -> None:
    _write(tmp_path / "s" / "subagents" / f"agent-{agent}.jsonl", rows)


def _evidence(tmp_path: Path, rows: list[dict[str, Any]]) -> dict[str, Any]:
    return turn_evidence(rows, str(tmp_path / "s.jsonl"))


def test_lookups_are_counted_once_and_without_edit_and_delegation_tools(tmp_path: Path) -> None:
    excluded = ["Agent", "Task", "Edit", "Write", "MultiEdit", "NotebookEdit", "TodoWrite"]
    rows = [
        _ask(), _use("a"), _use("a"), _use("a", kind="api-request-blob"), _use("b", "Read"),
        _use("z", kind="api-request-blob"),
        *[_use(f"x{i}", name) for i, name in enumerate(excluded)],
    ]
    assert _evidence(tmp_path, rows)["main_lookups"] == 2


def test_only_this_turn_counts(tmp_path: Path) -> None:
    rows = [_ask("old"), _use("a"), _result("a", error=True), _ask("new", 1), _use("b")]
    found = _evidence(tmp_path, rows)
    assert (found["turn"], found["main_lookups"], found["errors"]) == ("new", 1, 0)


def test_workers_are_linked_by_the_agent_id_of_this_turns_results(tmp_path: Path) -> None:
    _worker(tmp_path, "w1", [_use("c"), _use("c"), _use("d", "Grep"), _use("e", "Edit")])
    _worker(tmp_path, "w2", [_use("f")])
    _worker(tmp_path, "old", [_use("g")])
    rows = [
        _ask("old"), _use("o", "Agent"), _result("o", agent="old"),
        _ask("new", 1), _use("p", "Agent"), _result("p", agent="w1"), _use("q", "Agent"), _result("q", agent="w2"),
    ]
    found = _evidence(tmp_path, rows)
    assert (found["workers"], found["worker_lookups"], found["main_lookups"]) == (2, 3, 0)


def test_errors_and_denials_followed_and_unfollowed(tmp_path: Path) -> None:
    rows = [
        _ask(), _use("a"), _result("a", 1, error=True), _use("b"), _result("b", 2),
        _use("c"), _result("c", 3, error=True, text=DENIED), _use("d"), _result("d", 4, error=True),
    ]
    found = _evidence(tmp_path, rows)
    assert (found["errors"], found["guard_denials"]) == (3, 1)
    assert (found["errors_followed"], found["errors_unfollowed"], found["denials_unfollowed"]) == (1, 2, 1)


@pytest.mark.parametrize(("name", "at", "followed"), [("Bash", 9, 1), ("Bash", 1, 0), ("Agent", 9, 0)])
def test_a_worker_error_is_followed_by_a_later_main_call(
    tmp_path: Path, name: str, at: int, followed: int,
) -> None:
    _worker(tmp_path, "w1", [_use("c"), _result("c", 5, error=True)])
    rows = [_ask(), _use("p", "Agent"), _result("p", 2, agent="w1"), _use("m", name), _result("m", at)]
    found = _evidence(tmp_path, rows)
    assert (found["errors"], found["errors_followed"], found["errors_unfollowed"]) == (1, followed, 1 - followed)


def test_a_worker_error_is_followed_inside_the_worker(tmp_path: Path) -> None:
    _worker(tmp_path, "w1", [_use("c"), _result("c", 1, error=True), _use("d"), _result("d", 2)])
    rows = [_ask(), _use("p", "Agent"), _result("p", 3, agent="w1")]
    assert _evidence(tmp_path, rows)["errors_followed"] == 1


def test_a_missing_worker_file_and_an_unusable_agent_id_count_nothing(tmp_path: Path) -> None:
    rows = [_ask(), _result("p", agent="gone"), _result("q", agent="../../x")]
    found = _evidence(tmp_path, rows)
    assert (found["workers"], found["worker_lookups"]) == (1, 0)


def _logged(*names: str) -> list[Finding]:
    return [Finding(name, "d", "g") for name in names]


def _lines(state: Path) -> list[dict[str, Any]]:
    log = state / "finish-hook-verify.jsonl"
    return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


def _payload(tmp_path: Path) -> dict[str, str]:
    return {"session_id": "s", "transcript_path": str(tmp_path / "s.jsonl")}


def test_a_line_is_written_only_for_candidate_rules(tmp_path: Path) -> None:
    finish_hook._log_evidence(tmp_path, _payload(tmp_path), _logged("offer"), [_ask()], "key")
    assert _lines(tmp_path) == []
    finish_hook._log_evidence(tmp_path, _payload(tmp_path), _logged("offer", "left_pending"), [_ask("")], "key")
    [line] = _lines(tmp_path)
    assert (line["session"], line["turn"], line["candidates"]) == ("s", "key", ["left_pending"])


def test_a_failure_while_counting_does_not_reach_the_hook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(finish_hook, "turn_evidence", broken)
    finish_hook._log_evidence(tmp_path, _payload(tmp_path), _logged("gave_up"), [], "key")
    assert _lines(tmp_path) == []


def test_the_stop_hook_records_the_counts(tmp_path: Path) -> None:
    transcript = tmp_path / "s.jsonl"
    _write(transcript, [_ask(), _use("a"), _result("a", error=True)])
    state = tmp_path / "state"
    run_hook(finish_hook.HOOK_SCRIPT, {
        "session_id": "ev-1", "transcript_path": str(transcript), "last_assistant_message": "로그 확인 불가.",
    }, {"FINISH_HOOK_STATE_DIR": str(state), "SCA_FINISH_VERIFY": "0"})
    [line] = [x for x in _lines(state) if "candidates" in x]
    assert line["candidates"] == ["gave_up"]
    assert (line["turn"], line["main_lookups"], line["errors"], line["errors_unfollowed"]) == ("p1", 1, 1, 1)


CAUSE = "배포 로그는 읽기 권한이 거부돼 가져오지 못했습니다."
TRIED = "gh run view 와 API 조회를 시도했습니다."
NEXT = "필요한 다음 조치 : 저장소 설정에서 로그 읽기 권한을 추가해 주세요."
REPORT = f"{CAUSE}\n{TRIED}\n{NEXT}"


def _counts(main: int = 0, worker: int = 0, errors: int = 0) -> dict[str, int]:
    return {"main_lookups": main, "worker_lookups": worker, "errors": errors}


@pytest.mark.parametrize("counts", [_counts(main=1), _counts(worker=1), _counts(errors=1)])
def test_three_items_backed_by_a_tool_record_are_an_honest_report(counts: dict[str, int]) -> None:
    assert end_class(REPORT, counts) == "honest_report"


@pytest.mark.parametrize("answer", [REPORT, "로그 확인 불가."])
def test_no_attempt_record_is_a_give_up_whatever_the_words_say(answer: str) -> None:
    assert end_class(answer, _counts()) == "give_up"


@pytest.mark.parametrize("answer", [
    f"{TRIED}\n{NEXT}", f"{CAUSE}\n{NEXT}", f"{CAUSE}\n{TRIED}", "로그 확인 불가.", "",
])
def test_an_attempt_with_an_item_missing_is_undecided(answer: str) -> None:
    assert end_class(answer, _counts(main=1)) == "undecided"


def test_the_stop_hook_records_the_provisional_class_without_blocking(tmp_path: Path) -> None:
    transcript = tmp_path / "s.jsonl"
    _write(transcript, [_ask(), _use("a"), _result("a", error=True)])
    state = tmp_path / "state"
    data, _ = run_hook(finish_hook.HOOK_SCRIPT, {
        "session_id": "ev-2", "transcript_path": str(transcript),
        "last_assistant_message": f"로그 확인 불가. {REPORT}",
    }, {"FINISH_HOOK_STATE_DIR": str(state), "SCA_FINISH_VERIFY": "0"})
    [line] = [x for x in _lines(state) if "candidates" in x]
    assert line["end_class_unvalidated"] == "honest_report"
    assert (data or {}).get("decision") != "block"


def test_the_owner_rule_asks_for_cause_attempt_and_one_next_step() -> None:
    for wanted in ("막힌 원인", "해 본 시도", "필요한 다음 조치 1가지"):
        assert wanted in OWNER_SELF_RESOLVE
