"""Stop finish_hook run as a script: transcript in, block or pass out."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from hook_support import run_hook

from slack_cli_agent.guard import finish_hook, hookkit

pytestmark = pytest.mark.usefixtures("quality_rules_block")


class TestFinishHook:
    def test_missing_transcript_passes_with_blank_output(self, tmp_path: Path) -> None:
        payload = {
            "session_id": "fh-1",
            "transcript_path": str(tmp_path / "없는파일.jsonl"),
        }
        result, proc = run_hook(finish_hook.HOOK_SCRIPT, payload)
        assert proc.returncode == 0
        assert proc.stdout.strip() == ""
        assert result is None

    def test_blocks_twice_on_violation_and_releases_on_third(self, tmp_path: Path) -> None:
        transcript_path = tmp_path / "transcript.jsonl"
        transcript_path.write_text(
            json.dumps({
                "type": "user",
                "uuid": "turn-1",
                "message": {"role": "user", "content": "확인해줘"},
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        env = {
            "FINISH_HOOK_STATE_DIR": str(tmp_path / "state"),
            "TURN_DEADLINE_MONO": str(time.monotonic() + 10_000),
        }
        payload = {
            "session_id": "fh-2",
            "transcript_path": str(transcript_path),
            "last_assistant_message": (
                "지금까지 로그 두 건을 봤다.\n원하시면 나머지도 이어서 확인해 볼게요"
            ),
        }

        first, proc1 = run_hook(finish_hook.HOOK_SCRIPT, payload, env)
        assert proc1.returncode == 0
        assert first is not None and first["decision"] == "block" and first["reason"]

        second, proc2 = run_hook(finish_hook.HOOK_SCRIPT, payload, env)
        assert proc2.returncode == 0
        assert second is not None and second["decision"] == "block"

        third, proc3 = run_hook(finish_hook.HOOK_SCRIPT, payload, env)
        assert proc3.returncode == 0
        assert proc3.stdout.strip() == ""
        assert third is None

    def test_blocks_re_approval_request_after_completion_for_owner_with_no_history(self, tmp_path: Path) -> None:
        transcript_path = tmp_path / "owner-approval.jsonl"
        transcript_path.write_text(
            json.dumps({
                "type": "user",
                "uuid": "owner-approval-turn",
                "message": {
                    "role": "user",
                    "content": (
                        "[제약] 이번 턴 도구 안내\n"
                        "[이 요청의 값. 사람이 쓴 말이 아니라 봇이 붙인 것이다]\n\n"
                        "[19:32:59 오너 <@UOWNER>]\n완"
                    ),
                },
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        payload = {
            "session_id": "fh-owner-approval",
            "transcript_path": str(transcript_path),
            "last_assistant_message": (
                "인증 저장은 아직임.\n\n"
                "**위 권한으로 재인증하고 push하도록 승인해 주세요.**\n[[ASK]]"
            ),
        }
        env = {
            "FINISH_HOOK_STATE_DIR": str(tmp_path / "state"),
            "TURN_DEADLINE_MONO": str(time.monotonic() + 10_000),
            "TURN_TIER": "owner",
        }

        result, proc = run_hook(finish_hook.HOOK_SCRIPT, payload, env)

        assert proc.returncode == 0
        assert result is not None and result["decision"] == "block"
        assert "이미 승인된 실행" in result["reason"]

    def _knowledge_payload(self, tmp_path: Path) -> dict[str, Any]:
        transcript_path = tmp_path / "knowledge.jsonl"
        transcript_path.write_text(
            json.dumps({
                "type": "user", "uuid": "kn-turn",
                "message": {"role": "user", "content": "배차 정책 값 뜻 알려줘"},
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return {
            "session_id": "fh-kn",
            "transcript_path": str(transcript_path),
            "last_assistant_message": (
                "이번 턴 코드표를 처음부터 끝까지 자세히 정리해서 답한다. " * 12
                + "배차 정책 값 47 은 LEGACY_AI 를 뜻한다."
            ),
        }

    def test_a_code_table_sentence_in_a_knowledge_file_is_not_blocked(self, tmp_path: Path) -> None:
        """Knowledge files the engine passes count as evidence, so code-table readings are not blocked
        as unsupported."""
        knowledge = tmp_path / "knowledge.md"
        knowledge.write_text("dispatch_policy 값 : 47 = LEGACY_AI\n", encoding="utf-8")
        base_env = {
            "FINISH_HOOK_STATE_DIR": str(tmp_path / "state"),
            "TURN_DEADLINE_MONO": str(time.monotonic() + 10_000),
            # # Decide by a numeric heuristic instead of model verification, so no subprocess model is started.
            "SCA_FINISH_VERIFY": "0",
        }

        without, _ = run_hook(finish_hook.HOOK_SCRIPT, self._knowledge_payload(tmp_path), base_env)
        assert without is not None and without["decision"] == "block"

        (tmp_path / "state").mkdir(exist_ok=True)
        for leftover in (tmp_path / "state").glob("finish-hook-*"):
            leftover.unlink()
        with_knowledge, proc = run_hook(
            finish_hook.HOOK_SCRIPT, self._knowledge_payload(tmp_path),
            {**base_env, "SCA_FINISH_KNOWLEDGE_FILE": str(knowledge)},
        )
        assert proc.returncode == 0
        assert with_knowledge is None

    def _advisor_payload(self, tmp_path: Path) -> dict[str, Any]:
        transcript_path = tmp_path / "advisor.jsonl"
        transcript_path.write_text(
            json.dumps({
                "type": "user",
                "uuid": "adv-turn",
                "message": {"role": "user", "content": "A안 B안 중 뭐로 갈까"},
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return {
            "session_id": "fh-adv",
            "transcript_path": str(transcript_path),
            "last_assistant_message": "### 방안\n1. A안\n2. B안\n[[ASK]]",
        }

    def test_a_decisive_answer_in_an_advisor_active_turn_is_blocked_without_the_advisor(self, tmp_path: Path) -> None:
        env = {
            "FINISH_HOOK_STATE_DIR": str(tmp_path / "state"),
            "TURN_DEADLINE_MONO": str(time.monotonic() + 10_000),
            "POST_CHANNEL": "C_ADVISOR",
            "ADVISOR_ACTIVE": "1",
        }
        result, proc = run_hook(finish_hook.HOOK_SCRIPT, self._advisor_payload(tmp_path), env)
        assert proc.returncode == 0
        assert result is not None and result["decision"] == "block"

    def test_advisor_active_0_passes_even_with_channel_list(self, tmp_path: Path) -> None:
        env = {
            "FINISH_HOOK_STATE_DIR": str(tmp_path / "state"),
            "TURN_DEADLINE_MONO": str(time.monotonic() + 10_000),
            "POST_CHANNEL": "C_ADVISOR",
            "ADVISOR_CHANNELS": "C_ADVISOR,C_OTHER",
            "ADVISOR_ACTIVE": "0",
        }
        result, proc = run_hook(finish_hook.HOOK_SCRIPT, self._advisor_payload(tmp_path), env)
        assert proc.returncode == 0
        assert proc.stdout.strip() == ""
        assert result is None

    def test_old_env_is_judged_by_channel_list(self, tmp_path: Path) -> None:
        """No ADVISOR_ACTIVE: the channel list decides, as before."""
        env = {
            "FINISH_HOOK_STATE_DIR": str(tmp_path / "state"),
            "TURN_DEADLINE_MONO": str(time.monotonic() + 10_000),
            "POST_CHANNEL": "C_ADVISOR",
            "ADVISOR_CHANNELS": "C_ADVISOR,C_OTHER",
        }
        result, proc = run_hook(finish_hook.HOOK_SCRIPT, self._advisor_payload(tmp_path), env)
        assert proc.returncode == 0
        assert result is not None and result["decision"] == "block"

    def test_same_decision_form_answer_passes_in_non_advisory_channel(self, tmp_path: Path) -> None:
        env = {
            "FINISH_HOOK_STATE_DIR": str(tmp_path / "state"),
            "TURN_DEADLINE_MONO": str(time.monotonic() + 10_000),
            "POST_CHANNEL": "C_PLAIN",
            "ADVISOR_CHANNELS": "C_ADVISOR,C_OTHER",
        }
        result, proc = run_hook(finish_hook.HOOK_SCRIPT, self._advisor_payload(tmp_path), env)
        assert proc.returncode == 0
        assert proc.stdout.strip() == ""
        assert result is None

    def _code_first_payload(self, tmp_path: Path) -> dict[str, Any]:
        transcript_path = tmp_path / "codefirst.jsonl"
        transcript_path.write_text(
            json.dumps({
                "type": "user",
                "uuid": "cf-turn",
                "message": {"role": "user", "content": "cm_v1 도 재무리포트로 분류하지?"},
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return {
            "session_id": "fh-cf",
            "transcript_path": str(transcript_path),
            "last_assistant_message": "트래커 기준으로 cm_v1 은 재무리포트예요. https://notion.so/abc",
        }

    def test_code_first_channel_blocks_when_only_documents_are_grounds(self, tmp_path: Path) -> None:
        """Wiring: when POST_CHANNEL is in CODE_FIRST_CHANNELS, the finish review
        blocks with code_first.
        """
        env = {
            "FINISH_HOOK_STATE_DIR": str(tmp_path / "state"),
            "TURN_DEADLINE_MONO": str(time.monotonic() + 10_000),
            "POST_CHANNEL": "C_CODE",
            "CODE_FIRST_CHANNELS": "C_CODE,C_OTHER",
        }
        result, proc = run_hook(finish_hook.HOOK_SCRIPT, self._code_first_payload(tmp_path), env)
        assert proc.returncode == 0
        assert result is not None and result["decision"] == "block"

    def test_same_document_answer_passes_in_non_code_priority_channel(self, tmp_path: Path) -> None:
        env = {
            "FINISH_HOOK_STATE_DIR": str(tmp_path / "state"),
            "TURN_DEADLINE_MONO": str(time.monotonic() + 10_000),
            "POST_CHANNEL": "C_PLAIN",
            "CODE_FIRST_CHANNELS": "C_CODE,C_OTHER",
        }
        result, proc = run_hook(finish_hook.HOOK_SCRIPT, self._code_first_payload(tmp_path), env)
        assert proc.returncode == 0
        assert proc.stdout.strip() == ""
        assert result is None


class TestStopOutcomeRecord:
    """The hook leaves its verdict for the interactive driver in SCA_STOP_OUTCOME_DIR."""

    def _outcomes(self, directory: Path) -> list[dict[str, Any]]:
        return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(directory.glob("StopOutcome-*.json"))]

    def test_allowed_stop_records_allow(self, tmp_path: Path) -> None:
        turn_dir = tmp_path / "turn"
        payload = {"session_id": "fh-o1", "prompt_id": "p1", "last_assistant_message": "답", "stop_hook_active": False}
        _, proc = run_hook(finish_hook.HOOK_SCRIPT, payload, {"SCA_STOP_OUTCOME_DIR": str(turn_dir)})
        assert proc.returncode == 0
        (record,) = self._outcomes(turn_dir)
        assert record["outcome"] == "allow" and record["prompt_id"] == "p1"
        assert record["last_assistant_message"] == "답" and record["stop_hook_active"] is False

    def test_blocked_stop_records_block(self, tmp_path: Path) -> None:
        transcript_path = tmp_path / "t.jsonl"
        transcript_path.write_text(
            json.dumps(
                {"type": "user", "uuid": "u1", "message": {"role": "user", "content": "확인해줘"}}, ensure_ascii=False,
            ) + "\n",
            encoding="utf-8",
        )
        env = {
            "FINISH_HOOK_STATE_DIR": str(tmp_path / "state"), "SCA_STOP_OUTCOME_DIR": str(tmp_path / "turn"),
            "TURN_DEADLINE_MONO": str(time.monotonic() + 10_000),
        }
        payload = {
            "session_id": "fh-o2", "transcript_path": str(transcript_path),
            "last_assistant_message": "지금까지 로그 두 건을 봤다.\n원하시면 나머지도 이어서 확인해 볼게요",
        }
        result, _ = run_hook(finish_hook.HOOK_SCRIPT, payload, env)
        assert result is not None and result["decision"] == "block"
        (record,) = self._outcomes(tmp_path / "turn")
        assert record["outcome"] == "block"

    def test_no_directory_records_nothing(self, tmp_path: Path) -> None:
        _, proc = run_hook(finish_hook.HOOK_SCRIPT, {"session_id": "fh-o3"})
        assert proc.returncode == 0
        assert not list(tmp_path.glob("**/StopOutcome-*"))

    def test_pending_teammates_record_defer(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(hookkit.AGENT_TEAMS_ENV, "1")
        payload = {"session_id": "fh-o4", "background_tasks": [{"id": "t1", "type": "teammate", "status": "running"}]}
        assert finish_hook._review_stop(payload) == ({}, "defer")
