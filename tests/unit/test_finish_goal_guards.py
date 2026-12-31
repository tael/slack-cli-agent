from __future__ import annotations

from slack_cli_agent.guard import review_rules
from slack_cli_agent.guard.finish_checks import ToolCall, Turn, ask_before_search, barrier_stop, done_without_evidence
from slack_cli_agent.guard.finish_review import REWRITE_BUDGET, decide, default_registry

STATE = "/Users/x/.shinji"
KEYCHAIN = ToolCall(name="Bash", input={"command": "security find-generic-password -s shinji -a bene"}, result="x")
MEMORY = ToolCall(name="Grep", input={"pattern": "bene", "path": "/Users/x/.shinji/memory"}, result="x")
VAULT = ToolCall(name="Read", input={"file_path": "/Users/x/Library/Mobile Documents/iCloud~md~obsidian/a.md"})
SECURE = ToolCall(name="Bash", input={"command": "secure-input request --label pw"}, result="ok")

ASK = "로그인 비밀번호를 알려 주세요."


def _names(turn: Turn) -> list[str]:
    return [f.name for f in decide(turn).findings]


def test_rules_are_registered_in_the_table() -> None:
    for name in ("ask_before_search", "barrier_stop", "done_without_evidence"):
        assert name in default_registry.names()
        assert default_registry.rules()[name].mode == review_rules.MODE_BLOCK


def test_ask_before_search_blocks_with_no_lookup() -> None:
    turn = Turn(answer=ASK, tool_calls=(ToolCall(name="Bash", input={"command": "ls"}),))
    assert ask_before_search(turn)
    decision = decide(turn)
    assert decision.action == "block"
    finding = next(f for f in decision.findings if f.name == "ask_before_search")
    assert "2종 이상" in finding.guidance
    assert "다시 쓴다" in finding.guidance


def test_ask_before_search_blocks_one_kind_even_repeated() -> None:
    turn = Turn(answer=ASK, tool_calls=(KEYCHAIN, KEYCHAIN))
    assert ask_before_search(turn) == "탐색 원천 1종(keychain), 필요 2종"


def test_ask_before_search_blocks_secure_input_call_without_answer_question() -> None:
    assert ask_before_search(Turn(answer="입력창을 띄웠음.", tool_calls=(SECURE, MEMORY), state_dir=STATE))


def test_ask_before_search_passes_with_two_kinds() -> None:
    assert ask_before_search(Turn(answer=ASK, tool_calls=(KEYCHAIN, MEMORY), state_dir=STATE)) is None
    assert ask_before_search(Turn(answer=ASK, tool_calls=(MEMORY, VAULT, SECURE), state_dir=STATE)) is None


def test_ask_before_search_passes_without_credential_question() -> None:
    assert ask_before_search(Turn(answer="계정 목록을 정리했음.", tool_calls=(KEYCHAIN,))) is None
    assert ask_before_search(Turn(answer="[[침묵]]")) is None
    assert ask_before_search(Turn(answer='문구 "비밀번호를 알려 주세요" 를 지웠음.')) is None


def test_barrier_stop_blocks_stop_phrase_without_route() -> None:
    for answer in ("가드가 막아 보류를 권함.", "보류 권고임.", "진행 여부를 정해 달라고 요청함."):
        assert barrier_stop(Turn(answer=answer)), answer
    decision = decide(Turn(answer="가드가 막아 멈춤."))
    assert decision.action == "block"
    finding = next(f for f in decision.findings if f.name == "barrier_stop")
    assert "우회 경로나 PR 설계" in finding.guidance


def test_barrier_stop_passes_with_bypass_or_design() -> None:
    assert barrier_stop(Turn(answer="가드가 막았지만 우회 경로로 처리함.")) is None
    assert barrier_stop(Turn(answer="보류를 권하나 가드 완화 PR 설계를 붙임.")) is None
    assert barrier_stop(Turn(answer="정해 달라는 것은 개선안 A, B 중 선택임.")) is None


def test_barrier_stop_passes_plain_answer_and_quote() -> None:
    assert barrier_stop(Turn(answer="배포 끝남.")) is None
    assert barrier_stop(Turn(answer='금지 문구 "보류 권고" 를 규칙에서 뺐음.')) is None


EVIDENCE_OK = (
    "증빙 : /tmp/shot/result.png",
    "증빙 : 슬랙 업로드 F0ABC12345X",
    "증빙 : /var/log/app.log 마지막 줄",
    "증빙 : `pytest -q` 출력 12 passed",
    "증빙 : https://example.com/status",
    "증빙 : https://github.com/org/repo/pull/12",
    "증빙 : 재조회 결과 상태 200",
    "증빙 : gh pr checks 전부 pass",
)


def test_done_without_evidence_blocks_bare_claim() -> None:
    assert done_without_evidence(Turn(answer="배포 완료함.")) == "증빙 줄 없음 / 교차 확인 줄 없음"
    decision = decide(Turn(answer="작업 종결."))
    assert decision.action == "block"
    finding = next(f for f in decision.findings if f.name == "done_without_evidence")
    assert "증빙 : " in finding.guidance
    assert "교차 확인 : " in finding.guidance


def test_done_without_evidence_blocks_unaccepted_evidence() -> None:
    answer = "배포 완료됨.\n증빙 : 잘 됨\n교차 확인 : 다시 봄"
    assert done_without_evidence(Turn(answer=answer)) == "증빙 줄에 인정 증빙 없음"


def test_done_without_evidence_blocks_missing_cross_check() -> None:
    answer = "배포 완료됨.\n증빙 : https://example.com/ok"
    assert done_without_evidence(Turn(answer=answer)) == "교차 확인 줄 없음"


def test_done_without_evidence_accepts_each_evidence_kind() -> None:
    for line in EVIDENCE_OK:
        answer = f"배포 완료함.\n{line}\n교차 확인 : 다른 경로로 같은 값 확인"
        assert done_without_evidence(Turn(answer=answer)) is None, line


def test_done_without_evidence_evidence_constant_names_every_kind() -> None:
    assert set(review_rules.ACCEPTED_EVIDENCE) == {"screenshot", "log", "url", "pr", "requery"}


def test_done_without_evidence_passes_without_claim() -> None:
    assert done_without_evidence(Turn(answer="조회 결과 3건이 남아 있음.")) is None
    assert done_without_evidence(Turn(answer="아직 완료되지 않았음.")) is None
    assert done_without_evidence(Turn(answer="끝났는지 확인할까?")) is None
    assert done_without_evidence(Turn(answer="[[침묵]]")) is None
    assert done_without_evidence(Turn(answer='"종결" 문구를 규칙에서 뺐음.')) is None


def test_rewrite_cap_is_the_shared_finish_budget() -> None:
    for name in ("ask_before_search", "barrier_stop", "done_without_evidence"):
        assert review_rules.RULES[[s.name for s in review_rules.RULES].index(name)].max_blocks is None
    assert REWRITE_BUDGET == 2


PROGRESS_REPORT = (
    "진행 중임. 조사까지 했고 코드 수정은 아직 없음. 닫은 이슈 : 0건.\n\n"
    "**남은 순서**\n"
    "1. #1 수정 PR 머지·반영 후 종결\n"
    "2. #2 근거 기록 후 보류 종료\n"
    "3. #3 확인 후 종결 여부 판정\n\n"
    "#6 은 손대지 않음."
)


def test_done_without_evidence_passes_remaining_plan() -> None:
    assert done_without_evidence(Turn(answer=PROGRESS_REPORT)) is None
    assert done_without_evidence(Turn(answer="#3 종결 여부는 내일 판정함.")) is None
    assert done_without_evidence(Turn(answer="#3 은 종결 예정임.")) is None


def test_done_without_evidence_blocks_claim_beside_a_plan() -> None:
    for answer in (
        "#1 머지 후 종결.",
        "남은 순서\n1. #2 는 확인 후 종결함",
        "**남은 순서**\n1. 수정 PR 후 종결\n\n#3 종결.",
        "**남은 순서**\n1. 수정 PR 후 종결\n#3 종결.",
    ):
        assert done_without_evidence(Turn(answer=answer)) is not None, answer


def test_done_without_evidence_passes_closing_that_only_modifies_a_noun() -> None:
    for answer in (
        "아직 PR 전이에요. 앞으로 진행 보고와 종결 보고에 모두 멘션을 붙일게요.",
        "맥 전환 건(#4)은 종결 보고 대상 아님.",
        "- 종결 조건 : 운영 기록에 값이 남는지 확인",
        "- 종결 ETA : 03:15 → 05:15",
        "- #5 : 운영 확인 뒤 종결 대상이라 열어 둠",
        "접속에 성공해야 종결 가능",
        "남은 일 : #6 종결 상태와 PR 연결 확인 못 함",
        "남은 일 : #6 종결 근거 확인 못 함",
    ):
        assert done_without_evidence(Turn(answer=answer)) is None, answer


def test_done_without_evidence_blocks_a_closing_stated_through_a_noun() -> None:
    for answer in (
        "종결 보고 : 배포가 끝났어요.",
        "종결 보고드려요. 배포가 끝났어요.",
        "#3 은 종결 상태예요.",
        "#3 종결 상태 확인됨.",
        "종결 근거 : 머지된 PR",
        "종결. 앞으로 종결 보고에 멘션을 붙일게요.",
    ):
        assert done_without_evidence(Turn(answer=answer)) is not None, answer


SCHEDULE_REPORT = (
    "진행 중임. 25R 완료 예정 04:20, 40R 종결 예정 07:30.\n\n"
    "| 구간 | 완료 예정 |\n|---|---|\n| 25R | 04:20 |\n| 40R 종결 | 07:30 |\n"
)


def test_done_without_evidence_passes_a_step_label_in_a_schedule_table() -> None:
    assert done_without_evidence(Turn(answer=SCHEDULE_REPORT)) is None


def test_done_without_evidence_blocks_claims_in_and_around_a_table() -> None:
    for answer in (
        "| 이슈 | 상태 |\n|---|---|\n| #3 종결 | 확인 |",
        "| 구간 | 완료 예정 | 상태 |\n|---|---|---|\n| 25R | 04:20 | 종결 |",
        "| 구간 | 완료 예정 |\n|---|---|\n| 25R 완료함 | 04:20 |",
        SCHEDULE_REPORT + "\n#3 종결.",
        SCHEDULE_REPORT + "\n| 이슈 | 상태 |\n|---|---|\n| #3 종결 | 확인 |",
    ):
        assert done_without_evidence(Turn(answer=answer)) is not None, answer
