"""A bare call, greeting or complaint skips the planner and the repeat-lookup block."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace
from typing import Any

import pytest

from slack_cli_agent.core.pipeline_env import EngineEnvMixin
from slack_cli_agent.core.pipeline_plan_prestart import PlanStageMixin
from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy
from slack_cli_agent.guard import finish_hook, main_direct, pending_ledger, plan_start, short_call
from slack_cli_agent.guard.delegation import AGENT_DELEGATION_ENV
from slack_cli_agent.guard.finish_checks import Turn, gave_up, left_pending, unable_unlooked

pytestmark = pytest.mark.usefixtures("quality_rules_block")

NAMES = ("신지",)
ANSWER = "확인 못 함. 이 효과 측정부터 할지, 다른 일을 먼저 할지 말해 주면 됨."


@pytest.mark.parametrize("text", ["신지", "안녕?", "hi", "<@U1> 신지!", "안녕하세요.", "Hello"])
def test_bare_call_or_greeting(text: str) -> None:
    assert short_call.is_call_only(text, NAMES)


@pytest.mark.parametrize("text", ["신지 로그 봐줘", "느려", "안녕 신지", "", "<@U1>", "?"])
def test_anything_else_keeps_the_planner(text: str) -> None:
    assert not short_call.is_call_only(text, NAMES)


def test_start_records_short_without_planner(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(plan_start.PLAN_GATE_ENV, "1")
    monkeypatch.setenv(AGENT_DELEGATION_ENV, "1")
    monkeypatch.setenv(short_call.SHORT_CALL_ENV, "1")
    transcript = str(tmp_path / "t.jsonl")
    assert plan_start.start({"transcript_path": transcript, "prompt": "신지"}) == "short"
    plan = json.loads(plan_start.plan_path(transcript).read_text(encoding="utf-8"))
    assert (plan["status"], plan["type"], plan["branches"]) == ("ok", "short", [])


@pytest.mark.parametrize(("extra", "direct", "kept"), [
    ({}, "Read", False),
    ({"agent_id": "a1"}, "Read", True),
    ({}, "", True),
])
def test_only_a_single_loop_main_turn_drops_the_earlier_plan(
    tmp_path, monkeypatch, extra: dict[str, str], direct: str, kept: bool,
) -> None:
    monkeypatch.delenv(plan_start.PLAN_GATE_ENV, raising=False)
    monkeypatch.setenv(AGENT_DELEGATION_ENV, "1")
    monkeypatch.setenv(main_direct.MAIN_DIRECT_ENV, direct)
    transcript = str(tmp_path / "t.jsonl")
    plan = plan_start.plan_path(transcript)
    plan.write_text("{}", encoding="utf-8")
    assert plan_start.start({"transcript_path": transcript, "prompt": "로그 봐줘", **extra}) == "off"
    assert plan.exists() is kept


@pytest.mark.parametrize("rule", [gave_up, unable_unlooked])
def test_repeat_lookup_block_only_off_for_short_call(rule) -> None:
    normal = Turn(answer=ANSWER)
    assert rule(Turn(answer=ANSWER, short_call=True)) is None
    if rule is unable_unlooked:
        assert rule(normal)


FEEDBACK_TEXTS = [
    "느려", "느림", "너무 느려", "<@U1> 진짜 느리네..", "신지 느려", "신지야 답답해", "느려 신지야", "아 또 느려ㅠㅠ",
    "응답이 너무 느려요", "별로야", "느려터졌어", "와 대박", "헐", "헐..", "ㅋㅋㅋ", "ㅠㅠ", "에휴", "하... 답답하네",
    "고마워", "수고했어!", "잘했어", "최고다", "너무하네", "어이없네", "아하 그렇구나", "안녕 신지", "좋은 아침",
]
DIRECTIVE_TEXTS = [
    "꺼줘", "배포해", "고쳐", "다시 해", "올려", "해줘", "빨리", "빨리 해", "해", "느려 고쳐",
    "느려, 다시 해", "느린 거 고쳐", "고마워 근데 꺼줘", "대박 올려", "별로야 다시", "답답하니까 올려",
    "왜?", "왜", "왜 느려", "왜 이렇게 느려?", "느려진 원인 봐", "진짜?", "정말?", "또?", "뭐야", "그래서?",
    "?", "...", "이상해", "안 돼", "틀렸어", "아니", "어", "응", "ㅇㅇ", "ㅇㅋ", "오케이", "좋아", "좋네", "굿",
    "ㄱㄱ", "늦어", "머지", "",
]


@pytest.mark.parametrize("text", FEEDBACK_TEXTS)
def test_short_complaint_is_feedback(text: str) -> None:
    assert short_call.kind(text, NAMES) == short_call.FEEDBACK


@pytest.mark.parametrize("text", DIRECTIVE_TEXTS)
def test_directive_or_unsure_keeps_the_planner(text: str) -> None:
    assert short_call.kind(text, NAMES) == ""


@pytest.mark.parametrize(("text", "has_context"), [("느려", True), ("신지", False)])
def test_hook_tells_only_a_complaint_to_answer_directly(
    tmp_path, monkeypatch, capsys, text: str, has_context: bool,
) -> None:
    monkeypatch.setenv(plan_start.PLAN_GATE_ENV, "1")
    monkeypatch.setenv(AGENT_DELEGATION_ENV, "1")
    monkeypatch.setenv(short_call.SHORT_CALL_ENV, short_call.kind(text, NAMES))
    data = {"transcript_path": str(tmp_path / "t.jsonl"), "prompt": text}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(data)))
    assert plan_start.main(["plan_start"]) == 0
    assert (short_call.FEEDBACK_CONTEXT[:8] in capsys.readouterr().out) is has_context


def _pipeline(awaiting: bool) -> Any:
    fake: Any = SimpleNamespace(_call_names=NAMES, _awaiting=SimpleNamespace(is_awaiting=lambda *_: awaiting))
    fake._short_call_kind = lambda ctx: EngineEnvMixin._short_call_kind(fake, ctx)
    return fake


@pytest.mark.parametrize(("text", "awaiting", "files", "expected"), [
    ("신지", False, (), {short_call.SHORT_CALL_ENV: short_call.CALL}),
    ("느려", False, (), {short_call.SHORT_CALL_ENV: short_call.FEEDBACK}),
    ("느려", True, (), {}),
    ("느려", False, ("a.png",), {}),
    ("고쳐", False, (), {}),
])
def test_pipeline_short_call_env(text: str, awaiting: bool, files: tuple[str, ...], expected: dict[str, str]) -> None:
    ctx: Any = SimpleNamespace(text=text, files=files, channel="D1", thread_ts="1.0")
    assert EngineEnvMixin._short_call_env(_pipeline(awaiting), (ctx, False)) == expected


@pytest.mark.parametrize(("flag", "expected"), [({}, True), ({short_call.SHORT_CALL_ENV: "1"}, False)])
def test_prestart_skipped_for_short_call(flag: dict[str, str], expected: bool) -> None:
    pipeline: Any = SimpleNamespace(_plan_prestart=True, _engine=SimpleNamespace(serving_name=lambda: "claude"))
    env = {plan_start.PLAN_GATE_ENV: "1", AGENT_DELEGATION_ENV: "1", **flag}
    assert PlanStageMixin._plan_prestart_applies(pipeline, env) is expected


def test_the_flag_reaches_the_hooks_through_the_engine_environment() -> None:
    env = ClaudeEnvironmentPolicy("bot").build({short_call.SHORT_CALL_ENV: short_call.FEEDBACK})
    assert env[short_call.SHORT_CALL_ENV] == short_call.FEEDBACK


BLOCKED_ANSWER = (
    "느린 것 맞음. 이번 \"느려\"는 짧은 피드백으로 분류돼 조회 없이 바로 답하는 것으로, "
    "#717이 운영에 반영된 것으로 추정함(버전과 #715 상태는 다시 조회하지 않았음).\n\n[[RECIPIENT:ASKER]]"
)
LEFT_ITEMS = ("- 아직 안 된 것 : #715(이어받기 때 재계획 생략)는 머지 전임.",)


def _stop(tmp_path, monkeypatch, flag: str, capsys) -> str:
    for key, value in {
        "TURN_TIER": "owner_trusted", "FINISH_HOOK_STATE_DIR": str(tmp_path),
        short_call.SHORT_CALL_ENV: flag, "SCA_FINISH_VERIFY": "0",
    }.items():
        monkeypatch.setenv(key, value)
    pending_ledger.write(tmp_path, "s1", LEFT_ITEMS)
    transcript = tmp_path / "t.jsonl"
    rows = [{"type": "user", "uuid": "u1", "message": {"content": "느려"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": BLOCKED_ANSWER}]}}]
    transcript.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    payload = {"session_id": "s1", "transcript_path": str(transcript), "last_assistant_message": BLOCKED_ANSWER}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload, ensure_ascii=False)))
    finish_hook.main(["finish_hook"])
    return capsys.readouterr().out


def test_stop_allows_the_feedback_reply_and_keeps_the_open_items(tmp_path, monkeypatch, capsys) -> None:
    assert _stop(tmp_path, monkeypatch, short_call.FEEDBACK, capsys) == ""
    assert pending_ledger.read(tmp_path, "s1") == LEFT_ITEMS


@pytest.mark.parametrize("flag", ["", short_call.CALL])
def test_stop_still_blocks_the_same_reply_on_other_turns(tmp_path, monkeypatch, capsys, flag: str) -> None:
    reason = json.loads(_stop(tmp_path, monkeypatch, flag, capsys))["reason"]
    assert "확인이나 다음 단계를 사람에게 미뤘다" in reason
    assert LEFT_ITEMS[0] in reason


ASKS_FOR_TARGET = "느린 건 바로 고쳐야 함. 어느 작업이 느렸는지 알려주면 그 턴 기록으로 원인 확인하겠음."


@pytest.mark.parametrize(("feedback", "blocked"), [(True, False), (False, True)])
def test_left_work_is_not_owed_on_a_feedback_turn(feedback: bool, blocked: bool) -> None:
    turn = Turn(answer=ASKS_FOR_TARGET, is_owner_turn=True, feedback=feedback)
    assert (left_pending(turn) is not None) is blocked


@pytest.mark.parametrize("text", ["꺼줘", "왜?"])
def test_directives_and_questions_are_not_feedback(text: str) -> None:
    assert short_call.kind(text, NAMES) == ""
