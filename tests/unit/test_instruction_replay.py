"""A resumed turn does not resend instruction blocks the session already received.

Only large unchanged blocks become references; changed and small blocks are sent as is.
"""

from __future__ import annotations

from pathlib import Path

from test_engine import SETTINGS, codex_profile, gemini_profile, request

from slack_cli_agent.engine.base import EngineResponse
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.footprint import utf8_bytes
from slack_cli_agent.engine.gemini import GeminiEngine
from slack_cli_agent.engine.instruction_replay import InstructionLedger, split_blocks

knowledge = "# 이 채널의 지식\n\n" + "정산 마감은 CREATED_AT 기준이다. " * 600 + "\n\n"
persona = "# 페르소나\n\n" + "건조체로 답한다. " * 300 + "\n\n"


def guideline(asker: str = "오너") -> str:
    return persona + knowledge + f"# 이번 요청\n\n질문자 : {asker}\n\n"


def success(session_id: str) -> EngineResponse:
    return EngineResponse(ok=True, body="답", session_id=session_id, model_actual=None,
                          elapsed=1.0, turns=None, usage=None)


def failure(session_id: str) -> EngineResponse:
    return EngineResponse(ok=False, body="", session_id=session_id, model_actual=None,
                          elapsed=1.0, turns=None, usage=None, failure_reason="nonzero_exit")


def first_turn(sid: str = "T1"):
    return request(resume=False, session_id=sid, system_prompt=guideline(), model="m")


def resumption(sid: str = "T1", asker: str = "오너"):
    return request(resume=True, session_id=sid, system_prompt=guideline(asker), model="m")


class TestBlockSplitting:
    def test_merged_equals_the_original_text(self) -> None:
        assert "".join(split_blocks(guideline())) == guideline()

    def test_it_splits_at_every_title(self) -> None:
        assert len(split_blocks(guideline())) == 3


class TestLedger:
    def test_sends_as_is_without_record(self) -> None:
        assert InstructionLedger().reduce("T1", guideline()) == guideline()

    def test_only_same_large_blocks_are_replaced_by_reference(self) -> None:
        ledger = InstructionLedger()
        ledger.record("T1", guideline("오너"))
        shortened_item = ledger.reduce("T1", guideline("정희윤"))
        assert "정산 마감은" not in shortened_item
        assert "「# 이 채널의 지식」" in shortened_item
        assert "질문자 : 정희윤" in shortened_item

    def test_a_changed_block_is_loaded_again(self) -> None:
        ledger = InstructionLedger()
        ledger.record("T1", guideline())
        changed = guideline().replace("CREATED_AT", "SUBMITTED_AT")
        assert "SUBMITTED_AT" in ledger.reduce("T1", changed)

    def test_does_not_apply_to_other_sessions(self) -> None:
        ledger = InstructionLedger()
        ledger.record("T1", guideline())
        assert ledger.reduce("T2", guideline()) == guideline()

    def test_forgets_from_oldest_session(self) -> None:
        ledger = InstructionLedger(max_sessions=1)
        ledger.record("T1", guideline())
        ledger.record("T2", guideline())
        assert ledger.reduce("T1", guideline()) == guideline()


class TestCodexResumeTurn:
    def test_resumption_turn_bytes_are_at_most_one_third_of_first_turn(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        first_item = engine.footprint_for(first_turn())
        engine.note_delivered(first_turn(), success("T1"))
        following = engine.footprint_for(resumption())
        assert following.total_bytes * 3 <= first_item.total_bytes
        prompt = engine.build_command(resumption())[-1]
        assert utf8_bytes(prompt) * 3 <= first_item.total_bytes
        assert "질문자 : 오너" in prompt

    def test_failed_turn_is_not_recorded(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        engine.note_delivered(first_turn(), failure("T1"))
        assert "정산 마감은" in engine.build_command(resumption())[-1]

    def test_does_not_record_resumption_turn_content(self, tmp_path: Path) -> None:
        """Resumed turn text can shrink via compaction; only the first turn developer_instructions is pinned."""
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        engine.note_delivered(resumption(), success("T1"))
        assert "정산 마감은" in engine.build_command(resumption())[-1]

    def test_first_turn_is_not_shortened(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        engine.note_delivered(first_turn(), success("T1"))
        command = " ".join(engine.build_command(first_turn()))
        assert "정산 마감은" in command


class TestGeminiResumeTurn:
    def test_resumption_turn_bytes_are_at_most_one_third_of_first_turn(self, tmp_path: Path) -> None:
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        first_item = engine.footprint_for(first_turn())
        engine.note_delivered(first_turn(), success("C1"))
        next_turn = resumption("C1")
        assert engine.footprint_for(next_turn).total_bytes * 3 <= first_item.total_bytes
        cmd = engine.build_command(next_turn)
        prompt = cmd[cmd.index("-p") + 1]
        assert "정산 마감은" not in prompt
        assert "질문자 : 오너" in prompt

    def test_records_with_conversation_id_issued_by_engine(self, tmp_path: Path) -> None:
        """The first-turn session_id is a placeholder; the real id comes from the response."""
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        engine.note_delivered(first_turn("자리표시자"), success("실제"))
        cmd = engine.build_command(resumption("실제"))
        assert "정산 마감은" not in cmd[cmd.index("-p") + 1]


class TestSubheading:
    def test_does_not_split_at_a_subheading(self) -> None:
        """Splitting on every ## in one knowledge file drops small blocks below the threshold,
        so most would be re-sent."""
        body = "# 파일\n\n" + "가" * 400 + "\n\n## 소제목\n\n" + "나" * 400 + "\n\n"
        assert split_blocks(body) == [body]


class TestRunnerRecords:
    def test_resume_turns_decrease_after_successful_turn(self, tmp_path: Path) -> None:
        from test_engine import FakeCompleted, pass_policy

        from slack_cli_agent.engine.runner import EngineRunner

        class response_pinned(GeminiEngine):
            def prepare(self, request) -> None:
                pass

            def parse(self, stdout: str, stderr: str, returncode: int) -> EngineResponse:
                return success("C1")

        engine = response_pinned(gemini_profile(tmp_path), SETTINGS)
        sent_item: list[list[str]] = []

        def fake_subprocess(cmd, cwd, timeout, env=None):
            sent_item.append(cmd)
            return FakeCompleted(stdout="", returncode=0)

        executor = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess,
                           environment_policy=pass_policy())
        executor.run(engine, first_turn("C1"))
        executor.run(engine, resumption("C1"))
        first_item, following = (cmd[cmd.index("-p") + 1] for cmd in sent_item)
        assert "정산 마감은" in first_item
        assert "정산 마감은" not in following
        assert utf8_bytes(following) * 3 <= utf8_bytes(first_item)


def boundary_guideline(owner: bool) -> str:
    """Prompt library sections have no `# ` heading, so the owner notice attaches to the previous block."""
    guidance = "지금 말을 건 사람은 소유자 본인이다." if owner else "지금 말을 건 사람은 소유자가 아니다."
    roster = "# 계정 핸들과 사람 이름\n\n" + "- U0000 : 오너\n" * 120 + "\n" + guidance + "\n\n"
    return persona + knowledge + roster


class TestThreadWhereAskerChanges:
    """Non-owner, owner, non-owner on one thread: the third turn boundary block must not become a
    reference, because the last copy under that title is the owner version and the model would read it so."""

    def _turns(self, engine, sid: str) -> list[str]:
        def to_send(req) -> str:
            cmd = engine.build_command(req)
            return cmd[cmd.index("-p") + 1] if "-p" in cmd else cmd[-1] + " ".join(cmd)

        sent = []
        first_item = request(resume=False, session_id=sid, system_prompt=boundary_guideline(False), model="m")
        sent.append(to_send(first_item))
        engine.note_delivered(first_item, success(sid))
        for owner in (True, False):
            req = request(resume=True, session_id=sid, system_prompt=boundary_guideline(owner), model="m")
            sent.append(to_send(req))
            engine.note_delivered(req, success(sid))
        return sent

    def test_codex_third_turn_carries_non_owner_boundary(self, tmp_path: Path) -> None:
        sent = self._turns(CodexEngine(codex_profile(tmp_path), SETTINGS), "T1")
        assert "소유자가 아니다" in sent[2]
        assert "「# 계정 핸들과 사람 이름」" not in sent[2]

    def test_the_non_owner_boundary_is_carried_on_the_gemini_third_turn(self, tmp_path: Path) -> None:
        sent = self._turns(GeminiEngine(gemini_profile(tmp_path), SETTINGS), "C1")
        assert "소유자가 아니다" in sent[2]
        assert "「# 계정 핸들과 사람 이름」" not in sent[2]

    def test_in_the_reverse_order_it_does_not_narrow_the_owner_turn_either(self) -> None:
        ledger = InstructionLedger()
        ledger.record("T1", boundary_guideline(True))
        ledger.record("T1", boundary_guideline(False), delivered=False)
        shortened_item = ledger.reduce("T1", boundary_guideline(True))
        assert "소유자 본인이다" in shortened_item
        assert "정산 마감은" not in shortened_item

    def test_same_version_continuing_references_again(self) -> None:
        ledger = InstructionLedger()
        ledger.record("T1", boundary_guideline(False))
        assert "「# 계정 핸들과 사람 이름」" in ledger.reduce("T1", boundary_guideline(False))

    def test_failed_attempt_also_changes_latest_version(self) -> None:
        """A failed call may still have reached the model; only ever err toward blocking references."""
        ledger = InstructionLedger()
        ledger.record("T1", boundary_guideline(False))
        ledger.record("T1", boundary_guideline(True), delivered=False)
        assert "소유자가 아니다" in ledger.reduce("T1", boundary_guideline(False))


class TestGeminiPeriodicFullTransmission:
    def test_a_continuing_resumption_turn_with_a_reference_reloads_the_whole(self, tmp_path: Path) -> None:
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        engine.note_delivered(first_turn("C1"), success("C1"))
        sent = []
        for _ in range(engine.instruction_refresh_after + 2):
            req = resumption("C1")
            cmd = engine.build_command(req)
            sent.append("정산 마감은" in cmd[cmd.index("-p") + 1])
            engine.note_delivered(req, success("C1"))
        n = engine.instruction_refresh_after
        assert sent == [False] * n + [True, False]

    def test_codex_does_not_reload_periodically(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        engine.note_delivered(first_turn(), success("T1"))
        for _ in range(6):
            req = resumption()
            assert "정산 마감은" not in engine.build_command(req)[-1]
            engine.note_delivered(req, success("T1"))
