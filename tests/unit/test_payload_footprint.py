from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

from test_engine import SETTINGS, claude_profile, codex_profile, gemini_profile, request

from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.footprint import (
    INSTRUCTION_TRANSPORT_NATIVE,
    INSTRUCTION_TRANSPORT_USER_PROMPT,
)
from slack_cli_agent.engine.gemini import GeminiEngine
from slack_cli_agent.engine.tool_selection import ToolSelection


class TestCountsBytes:
    def test_counts_in_utf8_bytes(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        footprint = engine.footprint_for(request(prompt="한글", system_prompt="지침"))
        assert footprint.user_prompt_bytes == 6
        assert footprint.instruction_bytes == 6

    def test_total_volume_is_sum_of_guideline_body_and_adapter_additions(self, tmp_path: Path) -> None:
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        footprint = engine.footprint_for(request(prompt="본문", system_prompt="지침"))
        assert footprint.total_bytes == (
            footprint.instruction_bytes + footprint.user_prompt_bytes + footprint.adapter_added_bytes
        )


class TestDeclaresDeliveryMethod:
    def test_claude_sends_guideline_separately(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        footprint = engine.footprint_for(request(resume=True, session_id="s1"))
        assert footprint.instruction_transport == INSTRUCTION_TRANSPORT_NATIVE
        assert footprint.instruction_replayed_on_resume is False

    def test_codex_new_turn_sends_guideline_separately(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        footprint = engine.footprint_for(request(resume=False))
        assert footprint.instruction_transport == INSTRUCTION_TRANSPORT_NATIVE
        assert footprint.instruction_replayed_on_resume is False

    def test_codex_resumption_turn_mixes_guideline_into_body(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        footprint = engine.footprint_for(request(resume=True, session_id="s1"))
        assert footprint.instruction_transport == INSTRUCTION_TRANSPORT_USER_PROMPT
        assert footprint.instruction_replayed_on_resume is True

    def test_gemini_always_mixes_into_body(self, tmp_path: Path) -> None:
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        newcomer = engine.footprint_for(request(resume=False))
        resumption = engine.footprint_for(request(resume=True, session_id="s1"))
        assert newcomer.instruction_transport == INSTRUCTION_TRANSPORT_USER_PROMPT
        assert newcomer.instruction_replayed_on_resume is False
        assert resumption.instruction_replayed_on_resume is True


class TestAllEnginesDeclare:
    def test_missing_declaration_is_a_contract_violation(self, tmp_path: Path) -> None:
        building: list[tuple[Any, Any]] = [
            (ClaudeEngine, claude_profile), (CodexEngine, codex_profile), (GeminiEngine, gemini_profile),
        ]
        for category, profile in building:
            footprint = category(profile(tmp_path), SETTINGS).footprint_for(request())
            assert footprint.instruction_transport in (
                INSTRUCTION_TRANSPORT_NATIVE, INSTRUCTION_TRANSPORT_USER_PROMPT,
            )


class TestLeavesAuditTrail:
    def _runs(self, tmp_path: Path, audit: Any, **turn_request: Any) -> None:
        from test_engine import FakeCompleted, RecordingEngine, pass_policy

        from slack_cli_agent.engine.runner import EngineRunner

        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        EngineRunner(
            SETTINGS,
            subprocess_runner=lambda cmd, cwd, timeout, env=None: FakeCompleted(
                stdout="답변", returncode=0
            ),
            environment_policy=pass_policy(),
            audit=audit,
        ).run(engine, request(**turn_request))

    def test_size_and_delivery_method_are_recorded(self, tmp_path: Path) -> None:
        from test_engine_capability import _audit

        audit = _audit()
        self._runs(tmp_path, audit, prompt="본문", system_prompt="지침", request_id="req-1")
        category = [kind for kind, _ in audit.audit_records]
        assert "payload" in category
        field = next(f for kind, f in audit.audit_records if kind == "payload")
        assert field["user_prompt_bytes"] == 6
        assert field["instruction_transport"] == INSTRUCTION_TRANSPORT_NATIVE
        assert field["request_id"] == "req-1"

    def test_does_not_keep_the_original_prompt_text(self, tmp_path: Path) -> None:
        from test_engine_capability import _audit

        audit = _audit()
        self._runs(tmp_path, audit, prompt="비밀본문", system_prompt="비밀지침")
        serial = repr(audit.audit_records)
        assert "비밀본문" not in serial
        assert "비밀지침" not in serial

    def test_permission_grade_stays_in_same_row(self, tmp_path: Path) -> None:
        from test_engine_capability import _audit

        audit = _audit()
        self._runs(tmp_path, audit, request_id="req-t", turn_tier="owner")
        field = next(f for kind, f in audit.audit_records if kind == "payload")
        assert field["tier"] == "owner"


class TestDeclarationMatchesActualCommand:
    def _bytes_model_reads(self, cmd: list[str], *, flag_with_value: tuple[str, ...]) -> int:
        """Sum only the argv text passed verbatim to the model; the CLI strips flag names and
        TOML quotes. Flag names vary per engine because claude's -p takes no value."""
        sent_item = ""
        for i, tok in enumerate(cmd):
            if tok in flag_with_value:
                sent_item += cmd[i + 1]
            elif tok.startswith("developer_instructions="):
                sent_item += tomllib.loads(tok)["developer_instructions"]
            elif tok == "--":
                sent_item += cmd[i + 1]
        return len(sent_item.encode("utf-8"))

    def test_claude_sum_equals_actual_command(self, tmp_path: Path) -> None:
        engine, flag = ClaudeEngine(claude_profile(tmp_path), SETTINGS), ("--append-system-prompt",)
        turn_request = request(
            system_prompt="지침", prompt="본문", session_id="s1", readable_dirs=(tmp_path,),
        )
        footprint = engine.footprint_for(turn_request)
        model_reads = self._bytes_model_reads(engine.build_command(turn_request), flag_with_value=flag)
        assert footprint.total_bytes == model_reads

    def test_codex_new_turn_sum_equals_actual_command(self, tmp_path: Path) -> None:
        engine, flag = CodexEngine(codex_profile(tmp_path), SETTINGS), ()
        turn_request = request(resume=False, system_prompt="지침", prompt="본문", readable_dirs=(tmp_path,))
        footprint = engine.footprint_for(turn_request)
        model_reads = self._bytes_model_reads(engine.build_command(turn_request), flag_with_value=flag)
        assert footprint.total_bytes == model_reads

    def test_codex_new_turn_sends_path_guidance_even_without_guideline(self, tmp_path: Path) -> None:
        """A review path opens the session with empty instructions; codex has no --add-dir,
        so the read-path notice is the only way to tell it where to read."""
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        turn_request = request(resume=False, system_prompt="", readable_dirs=(tmp_path,))
        cmd = engine.build_command(turn_request)
        assert any(tok.startswith("developer_instructions=") for tok in cmd)
        assert engine.footprint_for(turn_request).adapter_added_bytes > 0
        assert engine.footprint_for(turn_request).total_bytes == self._bytes_model_reads(cmd, flag_with_value=())

    def test_codex_new_turn_sends_nothing_when_nothing_to_report(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path, {"sandbox": "danger-full-access"}), SETTINGS)
        turn_request = request(
            resume=False, system_prompt="", readable_dirs=(),
            tools=ToolSelection.unrestricted(),
        )
        cmd = engine.build_command(turn_request)
        assert not any(tok.startswith("developer_instructions=") for tok in cmd)
        assert engine.footprint_for(turn_request).adapter_added_bytes == 0
        assert engine.footprint_for(turn_request).total_bytes == self._bytes_model_reads(cmd, flag_with_value=())

    def test_codex_resumption_turn_sum_equals_actual_command(self, tmp_path: Path) -> None:
        engine, flag = CodexEngine(codex_profile(tmp_path), SETTINGS), ()
        turn_request = request(
            resume=True, session_id="s1", system_prompt="지침", prompt="본문",
            readable_dirs=(tmp_path,),
        )
        footprint = engine.footprint_for(turn_request)
        model_reads = self._bytes_model_reads(engine.build_command(turn_request), flag_with_value=flag)
        assert footprint.total_bytes == model_reads

    def test_gemini_total_equals_the_actual_command(self, tmp_path: Path) -> None:
        engine, flag = GeminiEngine(gemini_profile(tmp_path), SETTINGS), ("-p",)
        turn_request = request(system_prompt="지침", prompt="본문", readable_dirs=(tmp_path,))
        footprint = engine.footprint_for(turn_request)
        model_reads = self._bytes_model_reads(engine.build_command(turn_request), flag_with_value=flag)
        assert footprint.total_bytes == model_reads


class TestUnsentRequestsNotCounted:
    def test_a_blocked_request_leaves_no_transfer_volume(self, tmp_path: Path) -> None:
        from test_engine import FakeCompleted, pass_policy
        from test_engine_capability import _audit, _prepared_record_engine

        from slack_cli_agent.engine.capability import ExecutionRequirements, ToolRestriction
        from slack_cli_agent.engine.runner import EngineRunner

        audit = _audit()
        response = EngineRunner(
            SETTINGS,
            subprocess_runner=lambda cmd, cwd, timeout, env=None: FakeCompleted(
                stdout="답변", returncode=0
            ),
            environment_policy=pass_policy(),
            audit=audit,
        ).run(
            _prepared_record_engine(claude_profile(tmp_path), SETTINGS),
            request(requirements=ExecutionRequirements(
                tool_restriction=ToolRestriction.EXACT_ALLOWLIST,
            )),
        )
        assert response.ok is False
        assert [kind for kind, _ in audit.audit_records] == ["capability"]


class TestBudgetReportIncludedInPayloadRecord:
    def test_value_carried_by_request_remains_as_is(self, tmp_path: Path) -> None:
        from test_engine import FakeCompleted, pass_policy
        from test_engine_capability import _audit, _prepared_record_engine

        from slack_cli_agent.engine.runner import EngineRunner

        audit = _audit()
        EngineRunner(
            SETTINGS,
            subprocess_runner=lambda cmd, cwd, timeout, env=None: FakeCompleted(
                stdout="답변", returncode=0
            ),
            environment_policy=pass_policy(),
            audit=audit,
        ).run(
            _prepared_record_engine(claude_profile(tmp_path), SETTINGS),
            request(
                prompt="본문", system_prompt="지침", session_id="s1",
                budget_report={"budget_limited": True, "omitted_document_count": 2},
            ),
        )
        field = next(f for kind, f in audit.audit_records if kind == "payload")
        assert field["budget_limited"] is True
        assert field["omitted_document_count"] == 2

    def test_a_missing_value_leaves_no_field_either(self, tmp_path: Path) -> None:
        from test_engine import FakeCompleted, pass_policy
        from test_engine_capability import _audit, _prepared_record_engine

        from slack_cli_agent.engine.runner import EngineRunner

        audit = _audit()
        EngineRunner(
            SETTINGS,
            subprocess_runner=lambda cmd, cwd, timeout, env=None: FakeCompleted(
                stdout="답변", returncode=0
            ),
            environment_policy=pass_policy(),
            audit=audit,
        ).run(
            _prepared_record_engine(claude_profile(tmp_path), SETTINGS),
            request(prompt="본문", system_prompt="지침", session_id="s1"),
        )
        field = next(f for kind, f in audit.audit_records if kind == "payload")
        assert "budget_limited" not in field
