"""Finish-review judgment `deferred`: an answer that hands a check or a
reversible next step back to the person instead of doing it this turn."""

from __future__ import annotations

import pytest

from slack_cli_agent.guard import finish_review, pending_ledger
from slack_cli_agent.guard.finish_review import ToolCall, Turn

_WORKED = (ToolCall("Bash", {"command": "ls"}, "ok"),)


def _turn(answer: str, *, owner: bool = True) -> Turn:
    return Turn(answer=answer, user_prompt="왜 실패했는지 봐줘", tool_calls=_WORKED, is_owner_turn=owner)


def _blocked_by_deferred(turn: Turn) -> bool:
    decision = finish_review.decide(turn)
    return decision.action == "block" and any(f.name == "deferred" for f in decision.findings)


class TestReadCheckHandedBack:
    @pytest.mark.parametrize("ending", [
        "로그도 확인해 볼까요?",
        "배포 상태도 확인해 드릴까요?",
        "남은 일 있습니다, 확인해 볼까요?",
        "관련 코드를 살펴볼까요?",
        "DB 값을 조회할까요?",
    ])
    @pytest.mark.parametrize("owner", [True, False])
    def test_blocks_question_that_offers_a_lookup(self, ending: str, owner: bool):
        assert _blocked_by_deferred(_turn(f"원인은 X 입니다.\n{ending}", owner=owner))

    def test_ask_tag_does_not_excuse_a_lookup_question(self):
        assert _blocked_by_deferred(_turn("원인은 X 입니다.\n로그도 확인해 볼까요?\n[[ASK]]"))

    def test_allows_lookup_question_that_needs_an_external_send(self):
        turn = _turn("원인은 X 입니다.\n담당자에게 메일을 보내 확인해 볼까요?\n[[ASK]]")

        assert finish_review.deferred(turn) is None

    def test_allows_when_phrase_is_only_quoted(self):
        turn = _turn('금지 문구 "확인해 볼까요" 를 답에서 뺐습니다.')

        assert finish_review.deferred(turn) is None

    def test_question_in_the_middle_of_the_answer_is_not_an_ending(self):
        turn = _turn("먼저 로그를 확인해 볼까요 하고 열어 봤습니다.\n둘째 줄입니다.\n원인은 X 입니다.")

        assert finish_review.deferred(turn) is None


class TestUncheckedConfession:
    @pytest.mark.parametrize("line", [
        "배포 여부는 아직 확인하지 않았습니다.",
        "B 쪽은 아직 보지 않았습니다.",
        "테스트는 아직 돌리지 않았습니다.",
        "실제 값은 확인하지 않았습니다.",
        "로그는 아직 조회하지 않음.",
        "푸시는 기록이 없어 끝났는지 확인되지 않았습니다.",
        "재기동이 됐는지 확인되지 않았습니다.",
    ])
    @pytest.mark.parametrize("owner", [True, False])
    def test_blocks_answer_that_reports_a_skipped_check(self, line: str, owner: bool):
        assert _blocked_by_deferred(_turn(f"{line}\n원인은 X 로 봅니다.", owner=owner))

    def test_ask_tag_alone_does_not_excuse_a_skipped_check(self):
        assert _blocked_by_deferred(_turn("배포 여부는 아직 확인하지 않았습니다.\n[[ASK]]"))

    def test_allows_report_of_a_check_done_after_all(self):
        turn = _turn("아직 확인하지 않았던 두 건을 조회했고 둘 다 정상입니다.")

        assert finish_review.deferred(turn) is None

    def test_allows_system_or_person_as_the_subject(self):
        assert finish_review.deferred(_turn("서버가 인증서를 확인하지 않았습니다. 그래서 통과했습니다.")) is None
        assert finish_review.deferred(_turn("담당자가 알림을 확인하지 않았습니다. 그래서 늦었습니다.")) is None

    def test_allows_statement_that_nothing_is_left_unchecked(self):
        assert finish_review.deferred(_turn("아직 확인하지 않은 항목은 없습니다.\n원인은 X 입니다.")) is None

    def test_allows_check_registered_as_a_watch(self):
        turn = _turn(
            "적재를 시작했습니다. 완료 여부는 아직 확인하지 않았습니다.\n[[WATCH: 적재 작업 123 의 완료 상태]]"
        )

        assert finish_review.deferred(turn) is None

    def test_allows_check_that_waits_behind_an_approval(self):
        turn = _turn("운영 배포 뒤 상태는 아직 확인하지 않았습니다. 배포 승인이 먼저입니다.\n[[ASK]]")

        assert finish_review.deferred(turn) is None


class TestProceedQuestion:
    @pytest.mark.parametrize("ending", [
        "수정을 진행할까요?",
        "다음 단계로 넘어갈까요?",
        "어떻게 할까요?",
        "수정해 둘까요?",
    ])
    def test_blocks_owner_turn_that_asks_to_proceed(self, ending: str):
        assert _blocked_by_deferred(_turn(f"원인은 X 입니다.\n{ending}"))

    def test_other_tiers_may_ask_before_acting(self):
        turn = _turn("원인은 X 입니다.\n수정을 진행할까요?", owner=False)

        assert finish_review.deferred(turn) is None

    def test_blocks_offer_on_request_with_any_verb(self):
        assert _blocked_by_deferred(_turn("원인은 X 입니다.\n원하시면 정리해서 올리겠습니다."))

    def test_greeting_is_not_a_request(self):
        assert finish_review.deferred(_turn("안녕하세요.\n무엇을 도와드릴까요?")) is None

    def test_bot_set_phrase_comes_from_state_dir(self, tmp_path):
        answer = "정리했습니다.\n다른 것도 도와드릴까요?"
        assert finish_review.deferred(_turn(answer), {}) is not None
        (tmp_path / "rhetorical_stems.txt").write_text("도와드릴\n", encoding="utf-8")
        assert finish_review.deferred(_turn(answer), {"SCA_STATE_DIR": str(tmp_path)}) is None

    def test_grammar_stems_stay_builtin(self):
        assert finish_review.deferred(_turn("정리했습니다.\n다른 이유가 있을까요?"), {}) is None

    def test_rhetorical_question_is_not_a_request(self):
        assert finish_review.deferred(_turn("원인은 X 입니다.\n그럼 왜 어제는 통과했을까요? 캐시 때문입니다.")) is None
        assert finish_review.deferred(_turn("원인은 무엇일까요? X 입니다.")) is None


class TestApprovalWaitKept:
    """Irreversible work and explicit approval steps still wait for the person."""

    @pytest.mark.parametrize("answer", [
        "삭제 대상 3건입니다. 삭제를 진행할까요?\n[[ASK]]",
        "삭제 대상 3건입니다.\n진행할까요?",
        "주문 내용을 채웠습니다. Finish 버튼을 누를까요?",
        "공지 초안입니다.\n채널에 게시할까요?",
        "결제 금액은 3만원입니다.\n진행할까요?\n[[ASK]]",
        "운영 설정을 바꿔야 합니다.\n적용할까요?",
        "두 방안을 비교했습니다.\nA 안으로 진행할까요?\n[[ASK]]",
        "원하시면 담당자에게 메일로 발송하겠습니다.",
    ])
    def test_allows_approval_wait(self, answer: str):
        assert finish_review.deferred(_turn(answer)) is None

    def test_guidance_keeps_the_approval_exception(self):
        guidance = finish_review.decide(_turn("원인은 X 입니다.\n수정을 진행할까요?")).findings[0].guidance

        for word in ("삭제", "외부 발송", "비용", "운영", "[[ASK]]"):
            assert word in guidance


class TestLedgerCarriesSkippedCheck:
    def test_skipped_check_goes_to_the_ledger(self):
        items = pending_ledger.extract("원인은 X 입니다.\n배포 여부는 아직 확인하지 않았습니다.")

        assert items == ("배포 여부는 아직 확인하지 않았습니다.",)

    def test_check_done_after_all_leaves_nothing(self):
        assert pending_ledger.extract("아직 확인하지 않았던 두 건을 조회했고 둘 다 정상입니다.") == ()

    def test_context_text_finishes_items_after_a_new_question(self):
        text = pending_ledger.context_text(("남은 일 1건",))

        assert "답한 뒤 같은 턴에" in text
        assert "한 줄로만 남긴다" not in text
        for word in ("삭제", "외부 발송", "비용", "운영 반영", "[[ASK]]"):
            assert word in text


class TestOpenQuestion:
    @pytest.mark.parametrize("answer", [
        "점심 뭐 먹을까요? 저는 국밥이 좋습니다.",
        "왜 그랬을까요? 로그를 보면 타임아웃이었습니다.",
    ])
    def test_open_question_is_not_a_request_to_act(self, answer: str):
        assert finish_review.deferred(_turn(answer, owner=True)) is None

    def test_still_blocks_question_to_proceed(self):
        assert _blocked_by_deferred(_turn("수정했습니다.\n이어서 커밋할까요?", owner=True))
