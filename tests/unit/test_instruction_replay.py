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

지식 = "# 이 채널의 지식\n\n" + "정산 마감은 CREATED_AT 기준이다. " * 600 + "\n\n"
페르소나 = "# 페르소나\n\n" + "건조체로 답한다. " * 300 + "\n\n"


def 지침(질문자: str = "오너") -> str:
    return 페르소나 + 지식 + f"# 이번 요청\n\n질문자 : {질문자}\n\n"


def 성공(session_id: str) -> EngineResponse:
    return EngineResponse(ok=True, body="답", session_id=session_id, model_actual=None,
                          elapsed=1.0, turns=None, usage=None)


def 실패(session_id: str) -> EngineResponse:
    return EngineResponse(ok=False, body="", session_id=session_id, model_actual=None,
                          elapsed=1.0, turns=None, usage=None, failure_reason="nonzero_exit")


def 첫턴(sid: str = "T1"):
    return request(resume=False, session_id=sid, system_prompt=지침(), model="m")


def 재개(sid: str = "T1", 질문자: str = "오너"):
    return request(resume=True, session_id=sid, system_prompt=지침(질문자), model="m")


class Test블록_분할:
    def test_합치면_원문과_같다(self) -> None:
        assert "".join(split_blocks(지침())) == 지침()

    def test_제목마다_나눈다(self) -> None:
        assert len(split_blocks(지침())) == 3


class Test원장:
    def test_기록이_없으면_그대로_보낸다(self) -> None:
        assert InstructionLedger().reduce("T1", 지침()) == 지침()

    def test_같은_큰_블록만_참조로_바꾼다(self) -> None:
        원장 = InstructionLedger()
        원장.record("T1", 지침("오너"))
        줄인것 = 원장.reduce("T1", 지침("정희윤"))
        assert "정산 마감은" not in 줄인것
        assert "「# 이 채널의 지식」" in 줄인것
        assert "질문자 : 정희윤" in 줄인것

    def test_바뀐_블록은_다시_싣는다(self) -> None:
        원장 = InstructionLedger()
        원장.record("T1", 지침())
        바뀐 = 지침().replace("CREATED_AT", "SUBMITTED_AT")
        assert "SUBMITTED_AT" in 원장.reduce("T1", 바뀐)

    def test_다른_세션에는_적용하지_않는다(self) -> None:
        원장 = InstructionLedger()
        원장.record("T1", 지침())
        assert 원장.reduce("T2", 지침()) == 지침()

    def test_오래된_세션부터_잊는다(self) -> None:
        원장 = InstructionLedger(max_sessions=1)
        원장.record("T1", 지침())
        원장.record("T2", 지침())
        assert 원장.reduce("T1", 지침()) == 지침()


class Test코덱스_재개턴:
    def test_재개턴_바이트가_첫턴의_3분의1_이하다(self, tmp_path: Path) -> None:
        엔진 = CodexEngine(codex_profile(tmp_path), SETTINGS)
        첫 = 엔진.footprint_for(첫턴())
        엔진.note_delivered(첫턴(), 성공("T1"))
        다음 = 엔진.footprint_for(재개())
        assert 다음.total_bytes * 3 <= 첫.total_bytes
        prompt = 엔진.build_command(재개())[-1]
        assert utf8_bytes(prompt) * 3 <= 첫.total_bytes
        assert "질문자 : 오너" in prompt

    def test_실패한_턴은_기록하지_않는다(self, tmp_path: Path) -> None:
        엔진 = CodexEngine(codex_profile(tmp_path), SETTINGS)
        엔진.note_delivered(첫턴(), 실패("T1"))
        assert "정산 마감은" in 엔진.build_command(재개())[-1]

    def test_재개턴_내용은_기록하지_않는다(self, tmp_path: Path) -> None:
        """Resumed turn text can shrink via compaction; only the first turn developer_instructions is pinned."""
        엔진 = CodexEngine(codex_profile(tmp_path), SETTINGS)
        엔진.note_delivered(재개(), 성공("T1"))
        assert "정산 마감은" in 엔진.build_command(재개())[-1]

    def test_첫턴은_줄이지_않는다(self, tmp_path: Path) -> None:
        엔진 = CodexEngine(codex_profile(tmp_path), SETTINGS)
        엔진.note_delivered(첫턴(), 성공("T1"))
        명령 = " ".join(엔진.build_command(첫턴()))
        assert "정산 마감은" in 명령


class Test제미나이_재개턴:
    def test_재개턴_바이트가_첫턴의_3분의1_이하다(self, tmp_path: Path) -> None:
        엔진 = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        첫 = 엔진.footprint_for(첫턴())
        엔진.note_delivered(첫턴(), 성공("C1"))
        다음턴 = 재개("C1")
        assert 엔진.footprint_for(다음턴).total_bytes * 3 <= 첫.total_bytes
        cmd = 엔진.build_command(다음턴)
        prompt = cmd[cmd.index("-p") + 1]
        assert "정산 마감은" not in prompt
        assert "질문자 : 오너" in prompt

    def test_엔진이_발급한_대화_id로_기록한다(self, tmp_path: Path) -> None:
        """The first-turn session_id is a placeholder; the real id comes from the response."""
        엔진 = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        엔진.note_delivered(첫턴("자리표시자"), 성공("실제"))
        cmd = 엔진.build_command(재개("실제"))
        assert "정산 마감은" not in cmd[cmd.index("-p") + 1]


class Test하위_제목:
    def test_하위_제목에서는_나누지_않는다(self) -> None:
        """Splitting on every ## in one knowledge file drops small blocks below the threshold,
        so most would be re-sent."""
        본문 = "# 파일\n\n" + "가" * 400 + "\n\n## 소제목\n\n" + "나" * 400 + "\n\n"
        assert split_blocks(본문) == [본문]


class Test실행기가_기록한다:
    def test_성공한_턴_뒤_재개턴이_줄어든다(self, tmp_path: Path) -> None:
        from test_engine import FakeCompleted, 통과정책

        from slack_cli_agent.engine.runner import EngineRunner

        class 응답고정(GeminiEngine):
            def prepare(self, request) -> None:
                pass

            def parse(self, stdout: str, stderr: str, returncode: int) -> EngineResponse:
                return 성공("C1")

        엔진 = 응답고정(gemini_profile(tmp_path), SETTINGS)
        보낸것: list[list[str]] = []

        def fake_subprocess(cmd, cwd, timeout, env=None):
            보낸것.append(cmd)
            return FakeCompleted(stdout="", returncode=0)

        실행기 = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess,
                           environment_policy=통과정책())
        실행기.run(엔진, 첫턴("C1"))
        실행기.run(엔진, 재개("C1"))
        첫, 다음 = (cmd[cmd.index("-p") + 1] for cmd in 보낸것)
        assert "정산 마감은" in 첫
        assert "정산 마감은" not in 다음
        assert utf8_bytes(다음) * 3 <= utf8_bytes(첫)


def 경계지침(소유자: bool) -> str:
    """Prompt library sections have no `# ` heading, so the owner notice attaches to the previous block."""
    안내 = "지금 말을 건 사람은 소유자 본인이다." if 소유자 else "지금 말을 건 사람은 소유자가 아니다."
    명단 = "# 계정 핸들과 사람 이름\n\n" + "- U0000 : 오너\n" * 120 + "\n" + 안내 + "\n\n"
    return 페르소나 + 지식 + 명단


class Test질문자가_바뀌는_스레드:
    """Non-owner, owner, non-owner on one thread: the third turn boundary block must not become a
    reference, because the last copy under that title is the owner version and the model would read it so."""

    def _턴들(self, 엔진, sid: str) -> list[str]:
        def 보낼것(req) -> str:
            cmd = 엔진.build_command(req)
            return cmd[cmd.index("-p") + 1] if "-p" in cmd else cmd[-1] + " ".join(cmd)

        보낸 = []
        첫 = request(resume=False, session_id=sid, system_prompt=경계지침(False), model="m")
        보낸.append(보낼것(첫))
        엔진.note_delivered(첫, 성공(sid))
        for 소유자 in (True, False):
            req = request(resume=True, session_id=sid, system_prompt=경계지침(소유자), model="m")
            보낸.append(보낼것(req))
            엔진.note_delivered(req, 성공(sid))
        return 보낸

    def test_코덱스_세번째_턴에_비소유자_경계가_실린다(self, tmp_path: Path) -> None:
        보낸 = self._턴들(CodexEngine(codex_profile(tmp_path), SETTINGS), "T1")
        assert "소유자가 아니다" in 보낸[2]
        assert "「# 계정 핸들과 사람 이름」" not in 보낸[2]

    def test_제미나이_세번째_턴에_비소유자_경계가_실린다(self, tmp_path: Path) -> None:
        보낸 = self._턴들(GeminiEngine(gemini_profile(tmp_path), SETTINGS), "C1")
        assert "소유자가 아니다" in 보낸[2]
        assert "「# 계정 핸들과 사람 이름」" not in 보낸[2]

    def test_반대_순서에서도_소유자_턴을_좁히지_않는다(self) -> None:
        원장 = InstructionLedger()
        원장.record("T1", 경계지침(True))
        원장.record("T1", 경계지침(False), delivered=False)
        줄인것 = 원장.reduce("T1", 경계지침(True))
        assert "소유자 본인이다" in 줄인것
        assert "정산 마감은" not in 줄인것

    def test_같은_판이_이어지면_다시_참조한다(self) -> None:
        원장 = InstructionLedger()
        원장.record("T1", 경계지침(False))
        assert "「# 계정 핸들과 사람 이름」" in 원장.reduce("T1", 경계지침(False))

    def test_실패한_시도도_최신판을_바꾼다(self) -> None:
        """A failed call may still have reached the model; only ever err toward blocking references."""
        원장 = InstructionLedger()
        원장.record("T1", 경계지침(False))
        원장.record("T1", 경계지침(True), delivered=False)
        assert "소유자가 아니다" in 원장.reduce("T1", 경계지침(False))


class Test제미나이_주기적_전체전송:
    def test_참조한_재개턴이_이어지면_전체를_다시_싣는다(self, tmp_path: Path) -> None:
        엔진 = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        엔진.note_delivered(첫턴("C1"), 성공("C1"))
        보낸 = []
        for _ in range(엔진.instruction_refresh_after + 2):
            req = 재개("C1")
            cmd = 엔진.build_command(req)
            보낸.append("정산 마감은" in cmd[cmd.index("-p") + 1])
            엔진.note_delivered(req, 성공("C1"))
        n = 엔진.instruction_refresh_after
        assert 보낸 == [False] * n + [True, False]

    def test_코덱스는_주기적으로_다시_싣지_않는다(self, tmp_path: Path) -> None:
        엔진 = CodexEngine(codex_profile(tmp_path), SETTINGS)
        엔진.note_delivered(첫턴(), 성공("T1"))
        for _ in range(6):
            req = 재개()
            assert "정산 마감은" not in 엔진.build_command(req)[-1]
            엔진.note_delivered(req, 성공("T1"))
