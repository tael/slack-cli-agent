"""PreToolUse brief_guard: an investigating worker brief names targets and a stop condition."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import brief_guard

GOOD = (
    "범위 : src/slack_cli_agent/config/channel.py:40-80 와 channels.json\n"
    "목표 : `answer_top_level` 정의를 찾는다\n종료 : 정의를 찾으면 멈춘다. 조회는 5회 이내"
)
NO_TARGET = "범위 : 신지 봇 운영 기록 전체\n목표 : 멘션이 붙는 경로를 찾는다\n종료 : 찾으면 멈춘다"
NO_STOP = "범위 : channels.json\n목표 : 키 값을 읽는다\n종료 기한 : 8분 이내"
PROBE_1219 = (
    "범위 : 신지 봇 운영 기록(/Users/x/.shinji 아래 로그·state, 저장소 /Users/x/ops 코드와 profiles/shinji.json)\n"
    "목표 : 채널 루트 메시지 중 멘션이 들어간 사례를 찾고 경로를 특정한다. worker.boot.json 의 head 를 적는다.\n"
    "금지 : 파일 수정 금지. 반환 : 사례 ts 목록(최대 5건)\n종료 기한 : 8분 이내."
)


class _Turn:
    def __init__(self, tmp_path: Path) -> None:
        self.path = tmp_path / "s.jsonl"
        self.records: list[dict[str, Any]] = [{"type": "user", "message": {"role": "user", "content": "조사해줘"}}]
        self._n = 0

    def attempt(self, subagent: str, prompt: str, denied: bool) -> None:
        self._n += 1
        tid = f"t{self._n}"
        self.records.append({"type": "assistant", "message": {"id": f"m{self._n}", "content": [
            {"type": "tool_use", "id": tid, "name": "Agent", "input": {"subagent_type": subagent, "prompt": prompt}},
        ]}})
        text = "PreToolUse:Agent hook error: " + brief_guard.MARKER + " 거부" if denied else "결과"
        self.records.append({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": tid, "content": text},
        ]}})

    def check(self, subagent: str, prompt: str, **data: Any) -> hookkit.GuardResult | None:
        self.path.write_text("\n".join(json.dumps(r) for r in self.records), encoding="utf-8")
        payload = {
            "tool_name": "Agent", "transcript_path": str(self.path), "tool_use_id": "new",
            "tool_input": {"subagent_type": subagent, "prompt": prompt}, **data,
        }
        return brief_guard.check(hookkit.Call(payload, {}))


@pytest.mark.parametrize("worker", ["probe", "analyst", "lookup"])
def test_brief_with_targets_and_stop_passes(tmp_path: Path, worker: str) -> None:
    assert _Turn(tmp_path).check(worker, GOOD) is None


@pytest.mark.parametrize("prompt", [NO_TARGET, NO_STOP])
def test_brief_missing_a_part_is_denied_once_then_allowed(tmp_path: Path, prompt: str) -> None:
    turn = _Turn(tmp_path)
    first = turn.check("probe", prompt)
    assert first is not None and first.deny and first.deny.startswith(brief_guard.MARKER)
    turn.attempt("probe", prompt, denied=True)
    assert turn.check("probe", prompt) is None


def test_denial_of_an_earlier_request_does_not_count(tmp_path: Path) -> None:
    turn = _Turn(tmp_path)
    turn.attempt("probe", NO_TARGET, denied=True)
    turn.records.append({"type": "user", "message": {"role": "user", "content": "다른 요청"}})
    assert turn.check("probe", NO_TARGET) is not None


@pytest.mark.parametrize("worker", ["handoff", "coder", "slack", "verifier"])
def test_other_workers_are_not_judged(tmp_path: Path, worker: str) -> None:
    assert _Turn(tmp_path).check(worker, NO_TARGET) is None


def test_planner_worker_and_non_agent_calls_are_not_judged(tmp_path: Path) -> None:
    turn = _Turn(tmp_path)
    assert turn.check("planner", "plan") is None
    assert turn.check("probe", NO_TARGET, agent_id="a1") is None
    assert turn.check("probe", NO_TARGET, tool_name="Read") is None


def test_reason_lists_plan_sources(tmp_path: Path) -> None:
    turn = _Turn(tmp_path)
    plan = {"status": "ok", "finished_at": 1e12, "branches": [{"source": "channels.json"}, {"source": "channel.py"}]}
    Path(str(turn.path) + ".plan.json").write_text(json.dumps(plan), encoding="utf-8")
    result = turn.check("analyst", NO_TARGET)
    assert result is not None and result.deny and "계획의 원천: channels.json / channel.py" in result.deny


def test_replayed_probe_prompt_of_session_b6663223_is_denied_for_the_stop_condition(tmp_path: Path) -> None:
    # It named files, but only a time limit bounded it.
    assert brief_guard.has_target(PROBE_1219)
    assert not brief_guard.has_stop(PROBE_1219)
    result = _Turn(tmp_path).check("probe", PROBE_1219)
    assert result is not None and result.match == "종료 조건"


@pytest.mark.parametrize("url", [
    "https://example.com/guides/delegation-loop/", "http://example.com", "https://example.com/watch?v=abc",
])
def test_a_url_is_a_target(url: str) -> None:
    brief = f"범위(조회 대상): {url} 1개 페이지\n종료 조건: 본문을 끝까지 읽으면 멈춘다"
    assert brief_guard.missing_parts(brief) == []


def test_version_numbers_are_not_file_targets() -> None:
    assert not brief_guard.has_target("버전 3.11 과 1.2 를 본다")


def test_rendered_brief_for_an_investigating_worker_passes_the_stop_check() -> None:
    from slack_cli_agent.guard.pretool import plan_gate

    branch = {"source": "channels.json", "goal": "키 값 확인", "returns": "값"}
    assert brief_guard.has_stop(plan_gate.delegation_brief(branch, frozenset(), "probe"))
    assert not brief_guard.has_stop(plan_gate.delegation_brief(branch, frozenset(), "handoff"))


def _branch(source: str) -> dict[str, str]:
    return {"source": source, "goal": "멘션 경로 확인", "returns": "사례 목록"}


@pytest.mark.parametrize("worker", ["probe", "analyst", "lookup"])
def test_planner_template_source_examples_pass_brief_guard_on_the_first_try(tmp_path: Path, worker: str) -> None:
    from slack_cli_agent.config import planner_workers
    from slack_cli_agent.guard.pretool import plan_gate

    for example in planner_workers.INVESTIGATOR_SOURCE_EXAMPLES:
        brief = plan_gate.delegation_brief(_branch(example), frozenset(), worker)
        assert brief_guard.missing_parts(brief) == []
        assert _Turn(tmp_path).check(worker, brief) is None


def test_planner_prompt_carries_the_source_rule_only_with_workers() -> None:
    from slack_cli_agent.config.planner_workers import SOURCE_RULE
    from slack_cli_agent.guard import plan_start

    assert SOURCE_RULE in plan_start.planner_prompt(True)
    assert SOURCE_RULE not in plan_start.planner_prompt(False)


@pytest.mark.parametrize("worker", ["probe", "analyst", "lookup"])
def test_prose_only_source_brief_is_left_as_is_and_denied(tmp_path: Path, worker: str) -> None:
    from slack_cli_agent.guard.pretool import plan_gate

    brief = plan_gate.delegation_brief(_branch("봇 운영 로그"), frozenset(), worker)
    assert "범위: 봇 운영 로그 /" in brief
    result = _Turn(tmp_path).check(worker, brief)
    assert result is not None and result.deny and result.match == "조회 대상"


def test_delegation_note_teaches_the_target_and_stop_condition_brief_guard_checks() -> None:
    from slack_cli_agent.prompt.library import PromptLibrary

    note = PromptLibrary(Path("/does/not/exist")).text("FLOW_DELEGATION_NOTE")
    assert "종료 조건" in note and "검색어" in note
    example = "찾으면 멈춘다. 조회 5회 이내"
    assert note.count(example) == 1 and brief_guard.has_stop(example)


LABELLED_BRIEF = (
    "목표 : 멘션이 붙는 경로를 찾는다\n"
    "target: 신지 봇 멘션 처리 경로\n"
    "stop_condition: 첫 사례 확인\n"
    "output_format: 결론 한 줄, 근거 위치"
)


@pytest.mark.parametrize("worker", ["probe", "analyst", "lookup"])
def test_brief_with_schema_field_lines_is_not_denied_for_missing_keywords(tmp_path: Path, worker: str) -> None:
    assert brief_guard.missing_parts(LABELLED_BRIEF) == []
    assert _Turn(tmp_path).check(worker, LABELLED_BRIEF) is None


def test_empty_schema_field_lines_still_count_as_missing() -> None:
    assert not brief_guard.has_stop("stop_condition:\n")
    assert not brief_guard.has_target("target:\n")


def test_read_command_is_a_target() -> None:
    prompt = "범위: gh pr list --state merged --limit 20 / 목표: 리드타임 / 조회: 찾으면 멈춘다"
    assert brief_guard.missing_parts(prompt) == []


def test_forbidden_command_is_not_a_target() -> None:
    prompt = "범위: 운영 기록 전체 / 금지: gh pr list 실행 / 조회: 찾으면 멈춘다"
    assert brief_guard.missing_parts(prompt) == ["조회 대상"]
