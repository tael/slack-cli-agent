"""Guards on interactive turns that run agent-team teammates: teammate
messages are not new requests and an intermediate Stop is let through."""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from hook_support import run_hook

from slack_cli_agent.guard import finish_hook, hookkit
from slack_cli_agent.guard.pretool import delegation_guard

pytestmark = pytest.mark.usefixtures("quality_rules_block")

PREFIX = hookkit.TEAMMATE_MESSAGE_PREFIX
FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "teammate_turns"
BLOCKABLE = "지금까지 로그 두 건을 봤다.\n원하시면 나머지도 이어서 확인해 볼게요"


@pytest.fixture(autouse=True)
def _teams_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(hookkit.AGENT_TEAMS_ENV, "1")


def _rows() -> list[dict[str, Any]]:
    lines = (FIXTURES / "team_turn.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def _stops() -> list[dict[str, Any]]:
    return json.loads((FIXTURES / "stop_payloads.json").read_text(encoding="utf-8"))


def _upto_stop(index: int) -> list[dict[str, Any]]:
    """Rows written before the index-th Stop of the recorded team turn."""
    rows = _rows()
    texts = [
        i for i, r in enumerate(rows)
        if r["type"] == "assistant" and r["message"]["content"][0].get("type") == "text"
        and "ACK" not in r["message"]["content"][0]["text"]
    ]
    return rows[: texts[index] + 1]


def _write(path: Path, rows: Sequence[dict[str, Any]]) -> Path:
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return path


def _run(
    tmp_path: Path, rows: Sequence[dict[str, Any]], extra_env: dict[str, str] | None = None, **payload: Any,
) -> tuple[Any, list[str]]:
    state = tmp_path / "state"
    env = {"FINISH_HOOK_STATE_DIR": str(state), "TURN_DEADLINE_MONO": str(time.monotonic() + 10_000)}
    env.update(extra_env or {})
    body = {"session_id": "tm-1", "transcript_path": str(_write(tmp_path / "t.jsonl", rows)), **payload}
    result, proc = run_hook(finish_hook.HOOK_SCRIPT, body, env)
    assert proc.returncode == 0
    return result, sorted(p.name for p in state.glob("*")) if state.exists() else []


def _user(text: str) -> dict[str, Any]:
    return {"type": "user", "message": {"role": "user", "content": text}}


class TestIsTeammateMessage:
    def test_recorded_teammate_rows_match(self) -> None:
        matches = [hookkit.is_teammate_message(r) for r in _rows() if r["type"] == "user"]
        assert matches.count(True) == 2

    def test_block_list_content_matches(self) -> None:
        text = PREFIX + '\n<teammate-message teammate_id="a">x</teammate-message>'
        row = {"type": "user", "message": {"content": [{"type": "text", "text": text}]}}
        assert hookkit.is_teammate_message(row)

    @pytest.mark.parametrize("row", [
        _user("확인해줘"),
        _user("Stop hook feedback:\n고쳐"),
        {"type": "assistant", "message": {"content": [{"type": "text", "text": PREFIX}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t", "content": PREFIX}]}},
    ])
    def test_other_rows_do_not_match(self, row: dict[str, Any]) -> None:
        assert not hookkit.is_teammate_message(row)

    def test_teammate_message_is_not_human_input(self) -> None:
        rows = _rows()
        human = [i for i, r in enumerate(rows) if hookkit.is_human_input(r)]
        assert human == [0]
        assert hookkit.rows_since_human_input(rows)[0] is rows[0]

    def test_plain_user_prompt_is_human_input(self) -> None:
        assert hookkit.is_human_input(_user("확인해줘"))


class TestTeammatesPending:
    def test_pending_through_the_first_two_stops_and_settled_at_the_third(self) -> None:
        bg = _stops()[0]["background_tasks"]
        assert [hookkit.teammates_pending(_upto_stop(i), bg) for i in range(3)] == [True, True, False]

    def test_final_stop_with_running_background_tasks_is_not_pending(self) -> None:
        assert not hookkit.teammates_pending(_upto_stop(2), _stops()[2]["background_tasks"])

    def test_background_task_alone_counts_before_any_teammate_message(self) -> None:
        rows = [_user("팀으로")]
        assert hookkit.teammates_pending(rows, [{"type": "teammate", "status": "running"}])
        assert not hookkit.teammates_pending(rows, [{"type": "shell", "status": "running"}])
        assert not hookkit.teammates_pending(rows, [{"type": "teammate", "status": "completed"}])

    def test_no_teammates_is_never_pending(self) -> None:
        assert not hookkit.teammates_pending([_user("확인해줘")], [])
        assert not hookkit.teammates_pending([_user("확인해줘")], None)


class TestFinishHookIntermediateStop:
    def test_intermediate_stop_passes_without_review_or_state(self, tmp_path: Path) -> None:
        result, files = _run(tmp_path, _upto_stop(0), last_assistant_message=BLOCKABLE,
                             background_tasks=_stops()[0]["background_tasks"])
        assert result is None
        assert files == []

    def test_silence_marker_on_intermediate_stop_leaves_no_trace(self, tmp_path: Path) -> None:
        result, files = _run(tmp_path, _upto_stop(0), last_assistant_message="[[침묵]]",
                             background_tasks=_stops()[0]["background_tasks"])
        assert result is None
        assert files == []

    def test_final_stop_is_reviewed(self, tmp_path: Path) -> None:
        result, _ = _run(tmp_path, _upto_stop(2), last_assistant_message=BLOCKABLE,
                         background_tasks=_stops()[2]["background_tasks"])
        assert result is not None and result["decision"] == "block"

    def test_same_text_without_teammates_is_blocked_as_before(self, tmp_path: Path) -> None:
        result, _ = _run(tmp_path, [_user("확인해줘")], last_assistant_message=BLOCKABLE, background_tasks=[])
        assert result is not None and result["decision"] == "block"

    def test_stop_without_background_tasks_key_is_blocked_as_before(self, tmp_path: Path) -> None:
        result, _ = _run(tmp_path, [_user("확인해줘")], last_assistant_message=BLOCKABLE)
        assert result is not None and result["decision"] == "block"


class TestTurnKeyAndRetryDetection:
    def test_turn_key_is_stable_across_teammate_rows(self) -> None:
        rows = _rows()
        keys = {
            finish_hook._turn_key("s", hookkit.rows_since_human_input(rows[: n + 1]))
            for n in range(len(rows)) if rows[n]["type"] == "assistant"
        }
        assert len(keys) == 1

    def test_teammate_message_after_retry_prompt_keeps_retry_turn(self) -> None:
        from slack_cli_agent.core.markers import missing_recipient_prompt

        rows = [_user(missing_recipient_prompt()), _rows()[-2]]
        assert finish_hook._is_recipient_retry_turn(rows)

    def test_teammate_message_does_not_hide_a_normal_turn(self) -> None:
        assert not finish_hook._is_recipient_retry_turn([_user("확인해줘"), _rows()[-2]])


class TestDelegationRequestRecords:
    def test_teammate_rows_are_dropped_with_meta_rows(self) -> None:
        rows = _rows()
        kept = delegation_guard.request_records(rows)
        assert len(kept) == len(rows) - 2

    def test_rows_without_teammates_are_untouched(self) -> None:
        rows = [_user("a"), {"type": "user", "isMeta": True, "message": {"content": "Stop hook feedback:"}}]
        assert delegation_guard.request_records(rows) == rows[:1]


class TestAgentTeamsFlagOff:
    """Without the interactive opt-in flag the teammate rules stay inert."""

    def test_helper_reads_injected_environ(self) -> None:
        assert hookkit.agent_teams_enabled({hookkit.AGENT_TEAMS_ENV: "1"})
        assert not hookkit.agent_teams_enabled({})
        assert not hookkit.agent_teams_enabled({hookkit.AGENT_TEAMS_ENV: "0"})

    def test_prefixed_user_text_is_human_input_when_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(hookkit.AGENT_TEAMS_ENV)
        row = _user(PREFIX + "\n<teammate-message teammate_id=\"a\">x</teammate-message>")
        assert not hookkit.is_teammate_message(row)
        assert hookkit.is_human_input(row)
        assert hookkit.is_teammate_message(row, {hookkit.AGENT_TEAMS_ENV: "1"})

    def test_never_pending_when_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(hookkit.AGENT_TEAMS_ENV)
        bg = _stops()[0]["background_tasks"]
        assert not hookkit.teammates_pending(_upto_stop(0), bg)
        assert not hookkit.teammates_pending([_user("x")], [{"type": "teammate", "status": "running"}])

    def test_intermediate_stop_is_reviewed_like_main_when_off(self, tmp_path: Path) -> None:
        on, _ = _run(tmp_path, _upto_stop(0), last_assistant_message=BLOCKABLE,
                     background_tasks=_stops()[0]["background_tasks"])
        (tmp_path / "off").mkdir()
        off, _ = _run(tmp_path / "off", _upto_stop(0), {hookkit.AGENT_TEAMS_ENV: ""},
                      last_assistant_message=BLOCKABLE, background_tasks=_stops()[0]["background_tasks"])
        assert on is None
        assert off != on
