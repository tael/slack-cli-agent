"""Single-change lite path: planner field, guards, render, finish check, and the switch-off behaviour."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, ClassVar

import pytest

from slack_cli_agent.core import plan_prestart as core_plan_prestart
from slack_cli_agent.guard import finish_hook, hookkit, lite, lite_change, plan_agent, plan_prestart, plan_start
from slack_cli_agent.guard.finish_checks import ToolCall
from slack_cli_agent.guard.pretool import (
    dispatch,
    lite_counter,
    main_direct_guard,
    plan_agent_gate,
    plan_gate,
    plan_scope_guard,
)

BASE = {"TURN_ID": "C1:1.1", "AGENT_DELEGATION": "lookup,handoff", "PLAN_GATE": "1"}


@pytest.fixture(autouse=True)
def _state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(lite.STATE_DIR_ENV, str(tmp_path / "state"))
    for name in (lite.LITE_OPEN_ENV, lite_change.CHANGE_OPEN_ENV, lite_change.CHANGE_TARGETS_ENV):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def target(tmp_path: Path) -> Path:
    path = tmp_path / "real" / "channels.json"
    path.parent.mkdir()
    path.write_text("{}", encoding="utf-8")
    return path


@pytest.fixture
def transcript(tmp_path: Path) -> str:
    return str(tmp_path / "t.jsonl")


def _env(target: Path, **extra: str) -> dict[str, str]:
    return {**BASE, **lite_change.env_for(True, {"channels.json": target}, "/venv/bin/python"), **extra}


def _plan(transcript: str, **extra: Any) -> None:
    plan = {"type": "lite", "status": "ok", "started_at": time.time(), "change": {"target": "channels.json"}, **extra}
    lite.plan_file(transcript).write_text(json.dumps(plan), encoding="utf-8")


def _saved(transcript: str) -> dict[str, Any]:
    return json.loads(lite.plan_file(transcript).read_text(encoding="utf-8"))


def _call(transcript: str, env: dict[str, str], tool: str = "Read", **tool_input: Any) -> hookkit.Call:
    return hookkit.Call({"tool_name": tool, "tool_input": tool_input, "transcript_path": transcript}, env)


def _run(transcript: str, env: dict[str, str], tool: str, **tool_input: Any) -> hookkit.GuardResult | None:
    """One main call through the counter, the main-direct guard and the scope guard, in dispatch order."""
    call = _call(transcript, env, tool, **tool_input)
    lite_counter.check(call)
    return main_direct_guard.check(call) or plan_scope_guard.check(call)


def _verify(target: Path) -> str:
    return lite_change.verify_command(lite_change.targets(_env(target))["channels.json"])


class TestEnv:
    def test_closed_switch_gives_no_env(self, target: Path) -> None:
        assert lite_change.env_for(False, {"channels.json": target}, "py") == {}
        assert lite_change.targets({}) == {}

    def test_open_env_lists_the_allowlist(self, target: Path) -> None:
        found = lite_change.targets(_env(target))
        assert list(found) == ["channels.json"] and found["channels.json"].path == str(target)

    def test_quote_in_path_is_not_offered(self, tmp_path: Path) -> None:
        assert lite_change.env_for(True, {"channels.json": tmp_path / "a'b.json"}, "py") == {}

    def test_dispatch_registers_the_scope_guard_before_the_plan_gate(self) -> None:
        names = [name for name, _module, _bash in dispatch.ORDER]
        assert names.index("plan_scope_guard") < names.index("plan_agent_gate")


class TestPlanner:
    def test_prompt_and_schema_offer_the_allowlist(self, target: Path) -> None:
        env = _env(target)
        text = lite_change.with_section("head\n[요청]\n", env)
        assert "channels.json" in text and text.endswith("\n[요청]\n")
        schema = lite_change.with_schema({"properties": {}}, env)
        assert schema["properties"]["change"]["properties"]["target"]["enum"] == ["channels.json"]

    def test_closed_switch_leaves_prompt_and_schema_alone(self) -> None:
        assert lite_change.with_section("head\n[요청]\n", {}) == "head\n[요청]\n"
        assert lite_change.with_schema({"properties": {}}, {}) == {"properties": {}}

    def test_prestart_call_carries_the_change_field(self, target: Path) -> None:
        _text, schema = core_plan_prestart.planner_call(_env(target), "채널 설정 바꿔줘", "")
        assert "change" in schema["properties"] and "change" not in schema["required"]
        _text, closed = core_plan_prestart.planner_call(BASE, "채널 설정 바꿔줘", "")
        assert "change" not in closed["properties"]

    def test_agent_prompt_carries_the_section(self, target: Path) -> None:
        assert "[단건 설정 변경]" in plan_agent.agent_prompt(env=_env(target))
        assert "[단건 설정 변경]" not in plan_agent.agent_prompt(env=BASE)

    @pytest.mark.parametrize("change", ["x", {"target": 3}, {}, None])
    def test_valid_plan_drops_a_malformed_change(self, change: Any) -> None:
        plan = plan_start.valid_plan({"type": "lite", "branches": [], "change": change})
        assert plan is not None and "change" not in plan

    def test_valid_plan_keeps_a_well_formed_change(self) -> None:
        plan = plan_start.valid_plan({"type": "lite", "branches": [], "change": {"target": "channels.json"}})
        assert plan is not None and plan["change"] == {"target": "channels.json"}


class TestSettle:
    def _settle(self, env: dict[str, str], request: str = "채널 모델을 바꿔줘", **plan: Any) -> dict[str, Any]:
        record: dict[str, Any] = {"type": "lite", "change": {"target": "channels.json"}, **plan}
        lite.settle_type(record, record, request, env)
        return record

    def test_open_switch_keeps_lite_without_the_general_gate(self, target: Path) -> None:
        record = self._settle(_env(target))
        assert record["type"] == "lite" and record["change"] == {"target": "channels.json"}

    def test_switch_off_is_the_old_behaviour(self) -> None:
        record = self._settle(BASE)
        assert record["type"] == "branch" and record["lite_shadow"] is True
        assert "change" not in record and record["lite_change_dropped"] == "스위치 꺼짐"

    def test_switch_off_with_general_gate_open_is_plain_lite(self) -> None:
        record = self._settle({**BASE, lite.LITE_OPEN_ENV: "1"})
        assert record["type"] == "lite" and "change" not in record

    def test_target_outside_the_allowlist_is_dropped(self, target: Path) -> None:
        record = self._settle(_env(target), change={"target": "profiles/x.json"})
        assert record["type"] == "branch" and "change" not in record
        assert record["lite_change_dropped"] == "허용 밖 대상"

    def test_forbidden_word_demotes_and_drops_the_change(self, target: Path) -> None:
        record = self._settle(_env(target), request="원인 조사해줘")
        assert record["type"] == "branch" and "change" not in record and "원인" in record["lite_demoted"]

    def test_lite_without_change_still_shadows_when_only_the_change_path_is_open(self, target: Path) -> None:
        record: dict[str, Any] = {"type": "lite"}
        lite.settle_type(record, record, "그냥 확인", _env(target))
        assert record["type"] == "branch" and record["lite_shadow"] is True


LOOKUP_REQUEST = "sca 저장소 origin/main 최근 커밋 3개 제목만 알려줘"
LOOKUP_BRIEF = "sca 저장소에서 git log origin/main -3 --format=%s 를 실행해 제목 3개를 최신순으로 반환하라"


class TestReadOnlyLookupIsNotAChange:
    """A planner that tags a lookup with change.target must not get the lookup's worker denied."""

    def _lookup_plan(self) -> dict[str, Any]:
        return {
            "type": "lite", "change": {"target": "channels.json"},
            "intent": "sca 저장소의 origin/main 최근 커밋 3개의 제목만 조회한다",
            "branches": [{"goal": "최근 커밋 3개 제목을 가져온다", "delegate": "handoff", "depends_on": []}],
        }

    def test_lookup_request_drops_the_change_field(self, target: Path) -> None:
        record = self._lookup_plan()
        lite.settle_type(record, record, LOOKUP_REQUEST, _env(target))
        assert "change" not in record and record["lite_change_dropped"] == "변경 요청 아님"
        assert record["type"] == "branch"

    def test_lookup_worker_brief_without_a_path_is_allowed(self, transcript: str, target: Path) -> None:
        record = self._lookup_plan()
        lite.settle_type(record, record, LOOKUP_REQUEST, _env(target))
        lite.plan_file(transcript).write_text(json.dumps({**record, "status": "ok"}), encoding="utf-8")
        call = _call(transcript, _env(target), "Agent", subagent_type="handoff", prompt=LOOKUP_BRIEF)
        assert plan_scope_guard.check(call) is None

    def test_real_change_request_keeps_the_field_and_still_needs_the_path(
        self, transcript: str, target: Path,
    ) -> None:
        record: dict[str, Any] = {"type": "lite", "change": {"target": "channels.json"}}
        lite.settle_type(record, record, "채널 모델을 opus 로 바꿔줘", _env(target))
        assert record["change"] == {"target": "channels.json"}
        lite.plan_file(transcript).write_text(json.dumps({**record, "status": "ok"}), encoding="utf-8")
        env = _env(target)
        thin = _call(transcript, env, "Agent", subagent_type="handoff", prompt="채널 모델을 opus 로 바꿔라")
        result = plan_scope_guard.check(thin)
        assert result is not None and "대상 파일 경로" in str(result.deny)
        brief = f"{target} 의 model 을 opus 로"
        named = _call(transcript, env, "Agent", subagent_type="handoff", prompt=brief)
        assert plan_scope_guard.check(named) is None


class TestCounterAndGuard:
    def test_target_read_edit_reread_and_verify_pass_without_promotion(self, transcript: str, target: Path) -> None:
        env, path = _env(target), str(target)
        _plan(transcript)
        assert _run(transcript, env, "Read", file_path=path) is None
        assert _run(transcript, env, "Edit", file_path=path, old_string="a", new_string="b") is None
        assert _run(transcript, env, "Read", file_path=path) is None
        assert _run(transcript, env, "Bash", command=_verify(target)) is None
        saved = _saved(transcript)
        assert lite.is_lite(saved) and "lite_promoted" not in saved
        assert lite.read_count("C1:1.1")["write"] == 0

    def test_tool_past_the_limit_promotes(self, transcript: str, target: Path) -> None:
        env = _env(target)
        _plan(transcript)
        for _ in range(lite_change.CHANGE_TOOL_LIMIT + 1):
            _run(transcript, env, "Read", file_path=str(target))
        assert f"{lite_change.CHANGE_TOOL_LIMIT + 1}회째" in _saved(transcript)["lite_promoted"]

    def test_live_sequence_locate_edit_reread_and_parse_never_promotes(self, transcript: str, target: Path) -> None:
        """Grep, Grep, Read, Edit, Read, loader Bash: the order that was denied in production."""
        env, path = _env(target), str(target)
        _plan(transcript)
        steps: list[tuple[str, dict[str, Any]]] = [
            ("Grep", {"pattern": "mention", "path": path}),
            ("Grep", {"pattern": "mention", "path": str(target.parent / "channel.py")}),
            ("Read", {"file_path": path, "limit": 18}),
            ("Edit", {"file_path": path, "old_string": "a", "new_string": "b"}),
            ("Read", {"file_path": path, "limit": 14}),
            ("Bash", {"command": _verify(target)}),
        ]
        for tool, tool_input in steps:
            assert _run(transcript, env, tool, **tool_input) is None, tool
        saved = _saved(transcript)
        assert lite.is_lite(saved) and "lite_promoted" not in saved
        assert lite.read_count("C1:1.1")["tool"] == 4

    def test_reread_before_the_edit_is_counted(self, transcript: str, target: Path) -> None:
        env = _env(target)
        _plan(transcript)
        for _ in range(lite_change.CHANGE_TOOL_LIMIT):
            _run(transcript, env, "Read", file_path=str(target))
        assert lite.read_count("C1:1.1")["tool"] == lite_change.CHANGE_TOOL_LIMIT

    def test_verification_after_the_edit_is_free_however_often_it_runs(self, transcript: str, target: Path) -> None:
        env, path = _env(target), str(target)
        _plan(transcript)
        _run(transcript, env, "Edit", file_path=path, old_string="a", new_string="b")
        for _ in range(lite_change.CHANGE_TOOL_LIMIT + 3):
            assert _run(transcript, env, "Read", file_path=path) is None
        assert lite.is_lite(_saved(transcript)) and lite.read_count("C1:1.1")["tool"] == 1

    def test_loader_line_with_a_write_is_not_free_after_the_edit(self, transcript: str, target: Path) -> None:
        env, path = _env(target), str(target)
        _plan(transcript)
        _run(transcript, env, "Edit", file_path=path, old_string="a", new_string="b")
        assert _run(transcript, env, "Bash", command=_verify(target) + " > /tmp/x") is not None
        assert "lite_promoted" in _saved(transcript)

    def test_symlink_and_relative_spellings_match(self, transcript: str, target: Path, tmp_path: Path) -> None:
        link = tmp_path / "link.json"
        link.symlink_to(target)
        env = _env(target)
        _plan(transcript)
        assert _run(transcript, env, "Edit", file_path=str(link), old_string="a", new_string="b") is None
        call = hookkit.Call({
            "tool_name": "Edit", "cwd": str(target.parent), "transcript_path": transcript,
            "tool_input": {"file_path": "../real/channels.json"},
        }, env)
        lite_counter.check(call)
        assert main_direct_guard.check(call) is None and lite.is_lite(_saved(transcript))

    def test_another_file_write_promotes_and_is_denied(self, transcript: str, target: Path, tmp_path: Path) -> None:
        env = _env(target)
        _plan(transcript)
        denied = _run(transcript, env, "Edit", file_path=str(tmp_path / "other.json"), old_string="a", new_string="b")
        assert denied is not None and denied.deny.startswith(main_direct_guard.MARKER)
        assert _saved(transcript)["lite_promoted"] == "저장소 쓰기"

    def test_write_tool_on_the_target_is_a_repo_write(self, transcript: str, target: Path) -> None:
        env = _env(target)
        _plan(transcript)
        denied = _run(transcript, env, "Write", file_path=str(target), content="{}")
        assert denied is not None and "lite_promoted" in _saved(transcript)

    def test_unrelated_bash_is_denied_and_loader_line_with_a_redirect_too(self, transcript: str, target: Path) -> None:
        env = _env(target)
        _plan(transcript)
        assert _run(transcript, env, "Bash", command="python3 -c 'print(1)'") is not None
        _plan(transcript)
        assert _run(transcript, env, "Bash", command=_verify(target) + " > /tmp/x") is not None

    @staticmethod
    def _history(transcript: str, *steps: tuple[str, str, str, str]) -> None:
        """Writes earlier worker calls as (id, subagent_type, prompt, result) transcript lines."""
        lines: list[dict[str, Any]] = [{"type": "user", "message": {"role": "user", "content": "요청"}}]
        for n, (use_id, kind, prompt, result) in enumerate(steps):
            lines.append({"type": "assistant", "message": {"id": f"m{n}", "role": "assistant", "content": [
                {"type": "tool_use", "id": use_id, "name": "Agent", "input": {"subagent_type": kind, "prompt": prompt}},
            ]}})
            lines.append({"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": use_id, "content": result},
            ]}})
        body = "\n".join(json.dumps(x, ensure_ascii=False) for x in lines)
        Path(transcript).write_text(body + "\n", encoding="utf-8")

    def test_handoff_naming_the_target_goes_through_and_never_promotes(
        self, transcript: str, target: Path,
    ) -> None:
        env = _env(target)
        _plan(transcript)
        for _ in range(3):
            assert _run(transcript, env, "Agent", subagent_type="handoff", prompt=f"{target} 의 키를 고친다") is None
        assert lite.is_lite(_saved(transcript))

    def test_other_worker_types_are_denied_with_the_next_calls_and_do_not_promote(
        self, transcript: str, target: Path,
    ) -> None:
        env = _env(target)
        _plan(transcript)
        for kind in ("analyst", "verifier", "probe", "lookup"):
            denied = _run(transcript, env, "Agent", subagent_type=kind, prompt="why")
            assert denied is not None and "[계획 밖 작업자]" in denied.deny
            assert "handoff" in denied.deny and "LITE_CHANGE_OK" in denied.deny
            assert os.path.realpath(target) in denied.deny
        assert lite.is_lite(_saved(transcript))

    def test_handoff_without_the_target_in_the_brief_is_turned_back(self, transcript: str, target: Path) -> None:
        _plan(transcript)
        denied = _run(transcript, _env(target), "Agent", subagent_type="coder", prompt="설정을 고친다")
        assert denied is not None and "경로" in denied.deny

    def test_second_worker_is_denied_with_the_verify_line_and_the_edit_fallback(
        self, transcript: str, target: Path,
    ) -> None:
        env = _env(target)
        _plan(transcript)
        self._history(transcript, ("u1", "handoff", f"{target} 수정", "수정했다"))
        denied = _run(transcript, env, "Agent", subagent_type="handoff", prompt=f"{target} 다시 조회")
        assert denied is not None and "이미 한 번" in denied.deny and "Read, Edit" in denied.deny
        assert lite.is_lite(_saved(transcript))

    def test_sequence_of_the_live_outlier_turns_ends_without_a_fan_out(self, transcript: str, target: Path) -> None:
        """Turns 3 and 9: a handoff before the plan existed, then verifier retried, planner, analysts."""
        env = _env(target)
        _plan(transcript)
        self._history(
            transcript,
            ("u1", "handoff", f"{target} 수정", "수정했다"),
            ("u2", "verifier", "재검증", "PreToolUse:Agent hook error: [계획 밖 작업자] x"),
        )
        for kind in ("verifier", "analyst", "analyst", "handoff"):
            assert _run(transcript, env, "Agent", subagent_type=kind, prompt=f"{target}") is not None
        grep_then_parse = f"grep -n C1 {target}; {_verify(target)}"
        direct = _run(transcript, env, "Bash", command=grep_then_parse)
        assert direct is not None and "LITE_CHANGE_OK" in direct.deny and "이어 붙이" in direct.deny
        assert _run(transcript, env, "Bash", command=_verify(target)) is None
        assert lite.is_lite(_saved(transcript))

    def test_denied_calls_of_any_guard_are_not_counted_as_the_one_worker(self, transcript: str, target: Path) -> None:
        env = _env(target)
        _plan(transcript)
        self._history(transcript, ("u1", "analyst", "why", "PreToolUse:Agent hook error: [계획 밖 작업자] x"))
        assert _run(transcript, env, "Agent", subagent_type="handoff", prompt=f"{target} 수정") is None

    def test_planner_call_is_not_denied(self, transcript: str, target: Path) -> None:
        _plan(transcript)
        assert _run(transcript, _env(target), "Agent", subagent_type="planner", prompt="x") is None

    def test_switch_off_means_the_old_guards(self, transcript: str, target: Path) -> None:
        env = {**BASE, lite.LITE_OPEN_ENV: "1"}
        _plan(transcript)
        denied = _run(transcript, env, "Edit", file_path=str(target), old_string="a", new_string="b")
        assert denied is not None and _saved(transcript)["lite_promoted"] == "저장소 쓰기"
        _plan(transcript)
        assert plan_scope_guard.check(_call(transcript, env, "Agent", subagent_type="analyst")) is None

    def test_a_plan_without_change_keeps_the_two_tool_limit(self, transcript: str, target: Path) -> None:
        env = _env(target, **{lite.LITE_OPEN_ENV: "1"})
        _plan(transcript, change=None)
        lite.plan_file(transcript).write_text(json.dumps({"type": "lite", "started_at": time.time()}), encoding="utf-8")
        for _ in range(3):
            _run(transcript, env, "Read", file_path=str(target))
        assert "3회째" in _saved(transcript)["lite_promoted"]

    def test_plan_agent_gate_lets_the_change_turn_through_without_the_general_gate(
        self, transcript: str, target: Path,
    ) -> None:
        _plan(transcript)
        call = _call(transcript, _env(target), "Agent", subagent_type="analyst")
        assert plan_agent_gate.check(call) is None


class TestRender:
    def test_guide_names_target_steps_and_the_loader_line(self, target: Path) -> None:
        text = lite_change.guide_text({"type": "lite", "change": {"target": "channels.json"}}, _env(target))
        assert os.path.realpath(target) in text and "원인 조사는 하지 않는다" in text
        assert "ChannelConfig" in text and "Read" in text and "Edit" in text and "handoff" in text

    def test_guide_is_empty_without_the_switch(self) -> None:
        assert lite_change.guide_text({"type": "lite", "change": {"target": "channels.json"}}, BASE) == ""

    def test_plan_block_names_one_handoff_and_has_no_fan_out_calls(
        self, target: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        for key, value in _env(target).items():
            monkeypatch.setenv(key, value)
        plan = {
            "type": "lite", "change": {"target": "channels.json"},
            "branches": [{"goal": "값 변경과 검증", "source": "channels.json", "delegate": "none", "returns": "값"}],
        }
        text = plan_gate.render(plan, delegation=True, force_parallel=True)
        assert "위임 : handoff" in text and "Agent(" not in text and "[단건 설정 변경]" in text
        assert "handoff 한 번" in text and "analyst, verifier, probe, lookup 은 부르지 않고" in text

    def test_branch_delegate_default_stays_handoff(self) -> None:
        branch = {"delegate": "none", "source": "x"}
        assert plan_gate.branch_delegate(branch, frozenset()) == "handoff"

    def test_change_plan_without_branches_is_still_injected(
        self, tmp_path: Path, target: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        for key, value in _env(target).items():
            monkeypatch.setenv(key, value)
        path = str(tmp_path / "s.jsonl")
        _plan(path, finished_at=time.time(), branches=[])
        verdict, context = plan_gate.decide({"transcript_path": path})
        assert verdict == "inject" and "[단건 설정 변경]" in context

    def test_render_leaves_out_the_guide_a_prestart_delivery_already_carried(
        self, tmp_path: Path, target: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # settle() hands the lite guide to the main itself; the plan block the gate
        # injects beside it must not repeat the same text.
        for key, value in _env(target).items():
            monkeypatch.setenv(key, value)
        path = str(tmp_path / "s.jsonl")
        _plan(path, finished_at=time.time(), branches=[], delivery="gate")
        verdict, context = plan_gate.decide({"transcript_path": path})
        assert verdict == "inject" and "[작업 순서]" in context
        assert "[단건 설정 변경]" not in context
        undelivered = {"type": "lite", "change": {"target": "channels.json"}}
        assert "[단건 설정 변경]" in plan_gate.render(undelivered)

    def test_prestart_settle_returns_the_guide(
        self, transcript: str, target: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        for key, value in _env(target).items():
            monkeypatch.setenv(key, value)
        plan_start._write_json(plan_start.plan_path(transcript), {"status": "pending", "started_at": time.time()})
        result = {
            "status": "ok", "elapsed_sec": 1.0,
            "plan": {"type": "lite", "done_when": [], "branches": [], "change": {"target": "channels.json"}},
        }
        text = plan_prestart.settle(transcript, result, delivery="prompt", wait_sec=0.0)
        assert "[단건 설정 변경]" in text and _saved(transcript)["change"] == {"target": "channels.json"}


def _calls(target: Path, *steps: tuple[str, dict[str, Any], str]) -> tuple[ToolCall, ...]:
    return tuple(ToolCall(name, tool_input, result) for name, tool_input, result in steps)


class TestVerification:
    def _target(self, path: Path) -> lite_change.Target:
        return lite_change.targets(_env(path))["channels.json"]

    def _edit(self, path: Path) -> tuple[str, dict[str, Any], str]:
        return ("Edit", {"file_path": str(path)}, "updated")

    def _read(self, path: Path) -> tuple[str, dict[str, Any], str]:
        return ("Read", {"file_path": str(path)}, "{}")

    def _parse(self, path: Path, result: str = "LITE_CHANGE_OK 1") -> tuple[str, dict[str, Any], str]:
        return ("Bash", {"command": _verify(path)}, result)

    def test_edit_then_reread_and_parse_is_verified(self, target: Path) -> None:
        calls = _calls(target, self._read(target), self._edit(target), self._read(target), self._parse(target))
        assert lite_change.unverified(calls, self._target(target)) is False

    def test_missing_parse_or_reread_or_failed_parse_is_unverified(self, target: Path) -> None:
        goal = self._target(target)
        assert lite_change.unverified(_calls(target, self._edit(target), self._read(target)), goal)
        assert lite_change.unverified(_calls(target, self._edit(target), self._parse(target)), goal)
        failed = _calls(target, self._edit(target), self._read(target), self._parse(target, "Traceback"))
        assert lite_change.unverified(failed, goal)

    def test_verification_before_the_last_edit_does_not_count(self, target: Path) -> None:
        calls = _calls(target, self._edit(target), self._read(target), self._parse(target), self._edit(target))
        assert lite_change.unverified(calls, self._target(target))

    def test_no_edit_means_nothing_to_verify(self, target: Path) -> None:
        assert lite_change.unverified(_calls(target, self._read(target)), self._target(target)) is False

    def test_a_loader_line_for_another_file_is_not_the_check(self, target: Path, tmp_path: Path) -> None:
        other = tmp_path / "other.json"
        wrong = ("Bash", {"command": _verify(other)}, "LITE_CHANGE_OK")
        calls = _calls(target, self._edit(target), self._read(target), wrong)
        assert lite_change.unverified(calls, self._target(target))


class TestFinishHook:
    def _stop(
        self, transcript: str, monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]], capsys: Any,
    ) -> tuple[bool, str]:
        reached = {"review": False}

        def fake_review(*_a: Any, **_k: Any) -> list[Any]:
            reached["review"] = True
            return []

        monkeypatch.setattr(finish_hook, "review", fake_review)
        lines = [{"type": "user", "uuid": "u1", "message": {"role": "user", "content": "채널 모델 바꿔줘"}}, *rows]
        Path(transcript).write_text("\n".join(json.dumps(r) for r in lines) + "\n", encoding="utf-8")
        monkeypatch.setattr(json, "load", lambda _f: {"session_id": "s", "transcript_path": transcript})
        finish_hook.main(["finish_hook"])
        return reached["review"], capsys.readouterr().out

    @staticmethod
    def _use(index: int, name: str, tool_input: dict[str, Any], result: str) -> list[dict[str, Any]]:
        uid = f"t{index}"
        return [
            {"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": uid, "name": name, "input": tool_input}]}},
            {"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": uid, "content": result}]}},
        ]

    def _answer(self) -> dict[str, Any]:
        return {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "바꿨다"}]}}

    def _env(self, monkeypatch: pytest.MonkeyPatch, target: Path) -> None:
        for key, value in _env(target).items():
            monkeypatch.setenv(key, value)

    def test_verified_turn_skips_the_model_review_silently(
        self, transcript: str, target: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any,
    ) -> None:
        self._env(monkeypatch, target)
        _plan(transcript)
        path = str(target)
        rows = [
            *self._use(1, "Read", {"file_path": path}, "{}"),
            *self._use(2, "Edit", {"file_path": path}, "ok"),
            *self._use(3, "Read", {"file_path": path}, "{}"),
            *self._use(4, "Bash", {"command": _verify(target)}, "LITE_CHANGE_OK 1"),
            self._answer(),
        ]
        reviewed, out = self._stop(transcript, monkeypatch, rows, capsys)
        assert reviewed is False and out == ""

    def test_unverified_turn_blocks_once_with_the_fixed_text(
        self, transcript: str, target: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any,
    ) -> None:
        self._env(monkeypatch, target)
        _plan(transcript)
        rows = [*self._use(1, "Edit", {"file_path": str(target)}, "ok"), self._answer()]
        reviewed, out = self._stop(transcript, monkeypatch, rows, capsys)
        assert reviewed is False and json.loads(out) == {"decision": "block", "reason": lite_change.BLOCK_REASON}
        reviewed, out = self._stop(transcript, monkeypatch, rows, capsys)
        assert reviewed is False and out == ""

    def test_switch_off_goes_to_the_normal_review(
        self, transcript: str, target: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any,
    ) -> None:
        _plan(transcript, type="branch", lite_shadow=True)
        rows = [*self._use(1, "Edit", {"file_path": str(target)}, "ok"), self._answer()]
        reviewed, out = self._stop(transcript, monkeypatch, rows, capsys)
        assert reviewed is True and "[단건 변경 검증]" not in out


class TestElapsed:
    def test_settled_record_without_started_at_still_promotes_on_elapsed(self, transcript: str, target: Path) -> None:
        env = _env(target)
        plan = {
            "type": "lite", "status": "ok", "finished_at": time.time() - 100, "elapsed_sec": 5.0,
            "change": {"target": "channels.json"},
        }
        lite.plan_file(transcript).write_text(json.dumps(plan), encoding="utf-8")
        _run(transcript, env, "Read", file_path=str(target))
        assert "경과 90초 초과" in _saved(transcript)["lite_promoted"]


class TestReplanAfterPromotion:
    """A promoted change turn must not loop: the re-plan is a normal branch plan the gate accepts."""

    LITE_PLAN: ClassVar[dict[str, Any]] = {
        "type": "lite", "branches": [], "done_when": ["끝"], "inputs": [], "ask": "",
        "output": {"form": "한 줄", "items": []}, "work": "some", "change": {"target": "channels.json"},
    }

    def test_replan_after_promotion_stays_branch_and_the_handoff_passes(
        self, transcript: str, target: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from slack_cli_agent.guard.posttool import plan_agent_result

        env = _env(target)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        _plan(transcript)
        for _ in range(lite_change.CHANGE_TOOL_LIMIT + 1):
            _run(transcript, env, "Grep", pattern="x", path=str(target))
        assert "lite_promoted" in _saved(transcript)
        # the main's next call lands on the plan gate and settles the pending plan as skipped
        plan_agent_gate.check(_call(transcript, env, "Read", file_path=str(target)))
        assert _saved(transcript)["status"] == "skipped" and "lite_promoted" in _saved(transcript)
        planner = {"subagent_type": "planner", "description": "계획", "prompt": "채널 설정 바꿔줘"}
        plan_agent_gate.check(_call(transcript, env, "Agent", **planner))
        reply = plan_agent_result.handle({
            "hook_event_name": "PostToolUse", "transcript_path": transcript, "tool_name": "Agent",
            "tool_input": planner, "tool_response": {"content": [{"type": "text", "text": json.dumps(self.LITE_PLAN)}]},
        })
        assert reply is not None
        saved = _saved(transcript)
        assert saved["status"] == "ok" and saved["type"] == "branch" and "change" not in saved
        handoff = _call(transcript, env, "Agent", subagent_type="handoff", prompt="verify")
        lite_counter.check(handoff)
        assert _saved(transcript)["status"] == "ok"
        assert plan_agent_gate.check(handoff) is None
