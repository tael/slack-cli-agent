"""Stop hook judgments of finish-review.

Each judgment function is pure over Turn/ToolCall value objects instead of parsing
the transcript, so tests build those objects by hand.
"""

from __future__ import annotations

import contextlib
import json

import pytest

from slack_cli_agent.guard import finish_review
from slack_cli_agent.guard.finish_review import JudgmentRegistry, RewriteBudget, StopDecision, ToolCall, Turn


def _turn(answer: str, **kwargs) -> Turn:
    return Turn(answer=answer, **kwargs)


class TestOffer:
    def test_blocks_when_answer_ends_with_offer_to_help(self):
        turn = _turn("지금까지 로그 두 건을 봤다.\n원하시면 나머지도 이어서 확인해 볼게요")

        hit = finish_review.offer(turn)

        assert hit is not None
        assert finish_review.decide(turn).action == "block"

    def test_allows_when_ask_tag_present(self):
        turn = _turn("삭제는 승인이 필요하다.\n원하시면 지금 바로 진행할게요\n[[ASK]]")

        assert finish_review.offer(turn) is None

    def test_blocks_approval_request_ending(self):
        turn = _turn("노트 두 개를 확인했다.\n1번부터 진행해도 되는지 확인 필요함.")

        assert finish_review.offer(turn) is not None

    def test_blocks_deferral_to_next_turn(self):
        turn = _turn("역링크를 달았다.\n남은 정리는 다음 턴에 이어서 진행함.")

        assert finish_review.offer(turn) is not None

    def test_allows_approval_request_with_ask_tag(self):
        turn = _turn("삭제는 되돌릴 수 없다.\n진행해도 되는지 확인 필요함.\n[[ASK]]")

        assert finish_review.offer(turn) is None

    def test_allows_when_offer_phrase_is_only_inside_a_quote(self):
        turn = _turn('지난 턴 금지 문구 "원하시면 이어서 볼게요" 를 다시 쓰지 않았다는 보고다.')

        assert finish_review.offer(turn) is None


class TestHandoff:
    def test_blocks_when_answer_hands_off_without_a_real_permission_wall(self):
        turn = _turn("이 턴에서는 권한 밖이라 할 수 없다. <@U000> 님께 요청해 주세요.")

        hit = finish_review.handoff(turn)

        assert hit is not None
        assert finish_review.decide(turn).action == "block"

    def test_allows_when_a_tool_call_actually_denied_permission(self):
        turn = _turn(
            "이 턴에서는 권한 밖이라 할 수 없다. <@U000> 님께 요청해 주세요.",
            tool_calls=(
                ToolCall(name="Bash", input={"command": "gh repo clone x"}, result="Permission to use denied"),
            ),
        )

        assert finish_review.handoff(turn) is None


class TestGaveUp:
    def test_records_without_blocking_when_lookup_failed(self):
        turn = _turn(
            "오더 상태를 조회하지 못했다.",
            tool_calls=(ToolCall(name="Bash", input={"command": "mbs.sh sql 1 'select 1'"}, result="error"),),
        )

        hit = finish_review.gave_up(turn)

        assert hit is not None
        assert (d := finish_review.decide(turn)).action == "allow" and [f.name for f in d.logged] == ["gave_up"]

    def test_forced_block_mode_blocks_once_even_after_repeated_bash(self):
        turn = _turn(
            "현재 사용량은 확인하지 못했습니다.",
            tool_calls=(
                ToolCall(name="Bash", input={"command": "a"}, result="error"),
                ToolCall(name="Bash", input={"command": "b"}, result="ok"),
            ),
        )

        modes, spent = {"gave_up": "block"}, RewriteBudget(spent=1, by_rule={"gave_up": 1})
        actions = [finish_review.decide(turn, budget=x, modes=modes).action for x in (None, spent)]
        assert actions == ["block", "allow"]


class TestStoppedUnfinished:
    def test_blocks_the_top40_answer(self):
        turn = _turn(
            "티켓은 만들었습니다. 다만 구독 삭제는 아직 실행하지 못했습니다. "
            "Tableau에 로그인할 수단이 없어서예요."
        )

        assert finish_review.stopped_unfinished(turn) is not None
        assert finish_review.decide(turn).action == "block"

    def test_allows_when_waiting_on_ask(self):
        turn = _turn("운영 반영은 진행하지 못했습니다. 승인 주시면 진행합니다.\n[[ASK]]\n[[NOWATCH]]")

        assert finish_review.stopped_unfinished(turn) is None

    def test_allows_finished_answer(self):
        turn = _turn("구독 28건을 해지했고 재조회 잔존은 0건입니다.")

        assert finish_review.stopped_unfinished(turn) is None

    @pytest.mark.parametrize("answer", [
        "구치파치 실제 경로 시험은 통과했지만 마메치 실제 경로 시험은 끝내지 못했어요.",
        "마메치는 코드 반영까지만 확인했고 검증은 마치지 못했습니다.",
        "재기동 후 통합 테스트를 완료하지 못했습니다.",
    ])
    def test_blocks_unfinished_test_report(self, answer):
        turn = _turn(answer)

        assert finish_review.stopped_unfinished(turn) is not None
        assert finish_review.decide(turn).action == "block"

    def test_allows_finished_test_report(self):
        turn = _turn("두 봇 모두 실제 한도 응답에서 codex 답변까지 3회씩 통과했습니다.")

        assert finish_review.stopped_unfinished(turn) is None


class TestRedundantApproval:
    @staticmethod
    def wrapped(current: str, past: str = "") -> str:
        return (
            "[제약] 승인이라는 단어가 있는 시스템 안내\n"
            "===== 지난 대화 =====\n"
            f"{past}\n"
            "===== 여기까지가 지난 대화다 =====\n\n"
            f"[19:32:59 오너 <@UOWNER>]\n{current}"
        )

    @pytest.mark.parametrize(
        ("current_input", "answer"),
        [
            (
                "재발방지. 조치. 즉시. 긴급.",
                "원격 반영만 남았음.\n\n**커밋을 push하도록 승인해 주세요.**\n[[ASK]]",
            ),
            (
                "완",
                "인증 저장은 아직임.\n\n**위 권한으로 재인증하고 push하도록 승인해 주세요.**\n[[ASK]]",
            ),
            (
                "이 문제를 해결해. 복구가 안 되면 심각함.",
                "수정 완료함.\n\n**원격 저장소에도 올릴까요?**\n[[ASK]]",
            ),
        ],
    )
    def test_blocks_approval_asked_again_after_authorization(self, current_input, answer):
        turn = _turn(answer, user_prompt=self.wrapped(current_input), is_owner_turn=True)

        assert finish_review.redundant_approval(turn) is not None
        assert finish_review.decide(turn).action == "block"

    def test_past_authorization_does_not_approve_a_new_question(self):
        turn = _turn(
            "운영 반영은 영향 범위 선택이 필요함.\n\n**전체에 반영할까요?**\n[[ASK]]",
            user_prompt=self.wrapped("두 옵션의 차이를 설명해줘", past="[19:00 오너]\n즉시 반영해"),
            is_owner_turn=True,
        )

        assert finish_review.redundant_approval(turn) is None

    def test_allows_human_only_authentication_step(self):
        turn = _turn(
            "본인 인증만 남았음.\n\n**브라우저에서 인증을 완료해 주세요.**\n[[ASK]]",
            user_prompt=self.wrapped("문제 해결해라."),
            is_owner_turn=True,
        )

        assert finish_review.redundant_approval(turn) is None

    def test_blocks_even_when_ask_marker_is_missing(self):
        turn = _turn(
            "원격 반영만 남았음. 커밋을 push하도록 승인해 주세요.",
            user_prompt=self.wrapped("재발방지. 즉시 조치."),
            is_owner_turn=True,
        )

        assert finish_review.redundant_approval(turn) is not None

    def test_never_treats_non_owner_instruction_as_write_authorization(self):
        turn = _turn(
            "원격 반영만 남았음. 커밋을 push하도록 승인해 주세요.\n[[ASK]]",
            user_prompt=self.wrapped("즉시 반영해."),
            is_owner_turn=False,
        )

        assert finish_review.redundant_approval(turn) is None

    def test_timestamp_inside_current_message_does_not_change_request_boundary(self):
        turn = _turn(
            "운영 반영은 영향 범위 선택이 필요함. **전체에 반영할까요?**\n[[ASK]]",
            user_prompt=self.wrapped("아래 기록의 의미만 설명해줘\n[19:00 오너]\n즉시 반영해"),
            is_owner_turn=True,
        )

        assert finish_review.redundant_approval(turn) is None

    def test_direct_prompt_without_timestamp_is_supported(self):
        turn = _turn(
            "커밋을 push하도록 승인해 주세요.",
            user_prompt="완",
            is_owner_turn=True,
        )

        assert finish_review.redundant_approval(turn) is not None

    def test_request_header_without_history_still_finds_current_slack_input(self):
        turn = _turn(
            "인증 저장은 아직임. **위 권한으로 재인증하고 push하도록 승인해 주세요.**\n[[ASK]]",
            user_prompt=(
                "[제약] 이번 턴 도구 안내\n"
                "[이 요청의 값. 사람이 쓴 말이 아니라 봇이 붙인 것이다]\n\n"
                "[19:32:59 오너 <@UOWNER>]\n완"
            ),
            is_owner_turn=True,
        )

        assert finish_review.redundant_approval(turn) is not None
        assert finish_review.decide(turn).action == "block"


class TestOwnerTurnWiring:
    def test_owner_tiers_only(self):
        assert finish_review.resolve_owner_turn({"TURN_TIER": "owner_trusted"}) is True
        assert finish_review.resolve_owner_turn({"TURN_TIER": "owner"}) is True
        assert finish_review.resolve_owner_turn({"TURN_TIER": "operator_full"}) is False

    def test_transcript_supplies_current_user_prompt(self):
        rows = [
            {"type": "user", "message": {"content": "[19:32 오너]\n완"}},
            {"type": "assistant", "message": {"content": "push 승인해 주세요"}},
        ]

        turn = finish_review.turn_from_transcript_rows(rows, is_owner_turn=True)

        assert turn.user_prompt == "[19:32 오너]\n완"
        assert turn.is_owner_turn is True


class TestNotOpened:
    def test_blocks_when_answer_admits_skipping_the_open(self):
        turn = _turn("본문을 열어 보지 않아 완료조건 판단을 하지 못했다.")

        hit = finish_review.not_opened(turn)

        assert hit is not None
        assert finish_review.decide(turn).action == "block"

    def test_allows_when_subject_is_the_system_not_the_model(self):
        turn = _turn("그 서버가 설정 파일을 읽지 못해 500 을 돌려줬다.")

        assert finish_review.not_opened(turn) is None

    def test_blocks_when_unopened_original_leaves_a_guess(self):
        turn = _turn("어떤 워크플로인지는 원본 메시지를 열어 보지 않아 이름까지는 모릅니다.")

        assert finish_review.not_opened(turn) is not None

    def test_allows_reported_speech_about_the_rule(self):
        turn = _turn("원문을 열지 않았다고 쓰거나 그래서 모른다고 쓴 문장을 막도록 판정을 넓혔다.")

        assert finish_review.not_opened(turn) is None

    def test_allows_policy_sentence_about_not_reading_files(self):
        turn = _turn("마메치는 이 파일을 자동으로 읽지 않으므로 동작에는 영향이 없습니다.")

        assert finish_review.not_opened(turn) is None


class TestAbsenceUnopened:
    def test_blocks_when_ready_but_nothing_was_opened(self):
        turn = _turn(
            "로그가 수집되지 않아 규모를 측정할 수 없다.",
            user_prompt="단말 로그가 이제 수집되었으니 확인해보세요.",
        )

        hit = finish_review.absence_unopened(turn)

        assert hit is not None
        assert finish_review.decide(turn).action == "block"

    def test_allows_when_an_artifact_was_actually_opened(self):
        turn = _turn(
            "로그가 수집되지 않아 규모를 측정할 수 없다.",
            user_prompt="단말 로그가 이제 수집되었으니 확인해보세요.",
            tool_calls=(ToolCall(name="Read", input={"file_path": "/tmp/a.log"}, result="(empty)"),),
        )

        assert finish_review.absence_unopened(turn) is None

    def test_allows_when_user_did_not_say_anything_is_ready(self):
        turn = _turn("로그가 수집되지 않아 규모를 측정할 수 없다.", user_prompt="오늘 장애 원인이 뭐야?")

        assert finish_review.absence_unopened(turn) is None


class TestAdvisorSkipped:
    def test_blocks_decision_request_in_advisor_channel_without_fable_call(self):
        turn = _turn("### 방안\n1. A안\n2. B안\n[[ASK]]", is_advisor_channel=True)

        assert finish_review.advisor_skipped(turn) is True
        assert finish_review.decide(turn).action == "block"

    def test_agent_call_by_subagent_type_counts(self):
        turn = _turn(
            "### 방안\n1. A안\n2. B안\n[[ASK]]",
            is_advisor_channel=True,
            tool_calls=(ToolCall(name="Agent", input={"subagent_type": "advisor"}, result="ok"),),
        )

        assert finish_review.advisor_skipped(turn) is False
        assert finish_review.decide(turn).action != "block"

    def test_model_hint_comes_from_the_turn(self):
        turn = _turn(
            "### 방안\n1. A안\n2. B안\n[[ASK]]",
            is_advisor_channel=True,
            advisor_model_hint="my-advisor",
            tool_calls=(ToolCall(name="Agent", input={"model": "my-advisor-1"}, result="ok"),),
        )

        assert finish_review.decide(turn).action != "block"

    def test_active_env_wins_over_channel_list(self):
        env = {"POST_CHANNEL": "C1", "ADVISOR_CHANNELS": "C1"}
        assert finish_review.resolve_advisor_channel(env) is True
        assert finish_review.resolve_advisor_channel({**env, "ADVISOR_ACTIVE": "0"}) is False
        assert finish_review.resolve_advisor_channel({"ADVISOR_ACTIVE": "1"}) is True

    def test_allows_when_fable_was_called_this_turn(self):
        turn = _turn(
            "### 방안\n1. A안\n2. B안\n[[ASK]]",
            is_advisor_channel=True,
            tool_calls=(ToolCall(name="Agent", input={"model": "fable"}, result="ok"),),
        )

        assert finish_review.advisor_skipped(turn) is False

    def test_allows_when_fable_was_called_through_claude_cli(self):
        cmd = 'cd /tmp && timeout 300 ~/.local/bin/claude -p --model claude-fable-5-1 --tools "" < p.txt'
        turn = _turn(
            "### 방안\n1. A안\n2. B안\n[[ASK]]",
            is_advisor_channel=True,
            tool_calls=(ToolCall(name="Bash", input={"command": cmd}, result="ok"),),
        )

        assert finish_review.advisor_skipped(turn) is False

    def test_blocks_when_cli_call_used_another_model(self):
        cmd = "claude -p --model claude-sonnet-5-5 < p.txt"
        turn = _turn(
            "### 방안\n1. A안\n2. B안\n[[ASK]]",
            is_advisor_channel=True,
            tool_calls=(ToolCall(name="Bash", input={"command": cmd}, result="ok"),),
        )

        assert finish_review.advisor_skipped(turn) is True

    def test_allows_outside_advisor_channel(self):
        turn = _turn("### 방안\n1. A안\n2. B안\n[[ASK]]", is_advisor_channel=False)

        assert finish_review.advisor_skipped(turn) is False


class TestResolveAdvisorChannel:

    def test_true_when_current_channel_is_in_the_configured_set(self):
        env = {"POST_CHANNEL": "C002", "ADVISOR_CHANNELS": "C001,C002,C003"}

        assert finish_review.resolve_advisor_channel(env) is True

    def test_false_when_current_channel_is_not_configured(self):
        env = {"POST_CHANNEL": "C009", "ADVISOR_CHANNELS": "C001,C002"}

        assert finish_review.resolve_advisor_channel(env) is False

    def test_false_when_no_current_channel(self):
        assert finish_review.resolve_advisor_channel({"ADVISOR_CHANNELS": "C001"}) is False

    def test_false_when_set_unconfigured(self):
        assert finish_review.resolve_advisor_channel({"POST_CHANNEL": "C001"}) is False

    def test_accepts_whitespace_separated_ids(self):
        env = {"POST_CHANNEL": "C002", "ADVISOR_CHANNELS": "C001 C002\tC003"}

        assert finish_review.resolve_advisor_channel(env) is True

    def test_empty_env_is_false(self):
        assert finish_review.resolve_advisor_channel({}) is False


class TestCodeFirstDocOnly:

    _doc_only = "트래커에서 cm_v1 도 재무리포트로 분류하고 있어요. https://notion.so/abc 참고."

    def test_blocks_doc_only_answer_in_code_first_channel(self):
        turn = _turn(self._doc_only, is_code_first_channel=True)

        assert finish_review.code_first_doc_only(turn) is not None
        assert finish_review.decide(turn).action == "block"

    def test_allows_outside_code_first_channel(self):
        turn = _turn(self._doc_only, is_code_first_channel=False)

        assert finish_review.code_first_doc_only(turn) is None

    def test_allows_when_no_doc_basis(self):
        turn = _turn("배차 로직은 이렇게 동작합니다.", is_code_first_channel=True)

        assert finish_review.code_first_doc_only(turn) is None

    def test_allows_code_led_answer_with_code_lookup_and_repo_link(self, tmp_path):
        (tmp_path / "code_markers.txt").write_text("/Projects/\n", encoding="utf-8")
        turn = _turn(
            "assign.py:42 의 _pick() 이 최근접 기사를 고릅니다. "
            "https://github.com/org/repo/blob/main/assign.py#L42\n\n"
            "대조로 https://notion.so/abc 와 같습니다.",
            is_code_first_channel=True,
            tool_calls=(
                ToolCall(
                    name="Read",
                    input={"file_path": "/Users/x/Projects/repo/assign.py"},
                    result="def _pick(): ...",
                ),
            ),
        )

        assert finish_review.code_first_doc_only(turn, {"SCA_STATE_DIR": str(tmp_path)}) is None
        assert finish_review.code_first_doc_only(turn, {}) == "코드 조회 없음"

    def test_code_markers_file_names_read_wrappers(self, tmp_path):
        (tmp_path / "code_markers.txt").write_text("# 읽기 래퍼\n_read\\.sh\\b\n", encoding="utf-8")
        turn = _turn(
            "assign.py 의 _pick() 이 고릅니다. https://github.com/org/repo/blob/main/assign.py\n\n"
            "대조로 https://notion.so/abc 와 같습니다.",
            is_code_first_channel=True,
            tool_calls=(ToolCall(name="Bash", input={"command": "gh_read.sh org/repo assign.py"}, result="ok"),),
        )

        assert finish_review.code_first_doc_only(turn, {"SCA_STATE_DIR": str(tmp_path)}) is None
        assert finish_review.code_first_doc_only(turn, {}) == "코드 조회 없음"

    def test_doc_words_file_marks_doc_led_opening(self, tmp_path):
        (tmp_path / "doc_words.txt").write_text("트래커\n노션\n", encoding="utf-8")
        turn = _turn(
            "트래커 기준과 같습니다. https://github.com/org/repo/blob/main/x.py\n\n"
            "참고 https://notion.so/abc",
            is_code_first_channel=True,
            tool_calls=(ToolCall(name="Bash", input={"command": "git log -1"}, result="ok"),),
        )

        assert finish_review.code_first_doc_only(turn, {"SCA_STATE_DIR": str(tmp_path)}) == "문서 중심 서술"
        assert finish_review.code_first_doc_only(turn, {}) is None

    def test_blocks_when_repo_link_present_but_doc_leads(self):
        turn = _turn(
            "트래커 기준으로는 cm_v1 이 재무리포트입니다. "
            "https://notion.so/abc 코드도 같습니다 "
            "https://github.com/org/repo/blob/main/x.py",
            is_code_first_channel=True,
            tool_calls=(
                ToolCall(name="Bash", input={"command": "git log -1"}, result="ok"),
            ),
        )

        # Code lookup and repo link are present but a Notion link comes first, so the answer is doc-centered.
        assert finish_review.code_first_doc_only(turn) is not None

    def test_blocks_when_code_looked_up_but_no_repo_link(self):
        turn = _turn(
            "코드를 봤는데 notion 트래커와 같습니다 https://notion.so/abc",
            is_code_first_channel=True,
            tool_calls=(
                ToolCall(name="Bash", input={"command": "git show HEAD"}, result="ok"),
            ),
        )

        assert finish_review.code_first_doc_only(turn) is not None


class TestResolveCodeFirstChannel:

    def test_true_when_current_channel_is_in_the_configured_set(self):
        env = {"POST_CHANNEL": "C002", "CODE_FIRST_CHANNELS": "C001,C002,C003"}

        assert finish_review.resolve_code_first_channel(env) is True

    def test_false_when_current_channel_is_not_configured(self):
        env = {"POST_CHANNEL": "C009", "CODE_FIRST_CHANNELS": "C001,C002"}

        assert finish_review.resolve_code_first_channel(env) is False

    def test_false_when_no_current_channel(self):
        assert finish_review.resolve_code_first_channel({"CODE_FIRST_CHANNELS": "C001"}) is False

    def test_accepts_whitespace_separated_ids(self):
        env = {"POST_CHANNEL": "C002", "CODE_FIRST_CHANNELS": "C001 C002\tC003"}

        assert finish_review.resolve_code_first_channel(env) is True

    def test_empty_env_is_false(self):
        assert finish_review.resolve_code_first_channel({}) is False


class TestDeniedUnretried:
    def test_blocks_when_a_denied_target_was_never_retried(self):
        turn = _turn(
            "권한이 없어 확인하지 못했다.",
            tool_calls=(
                ToolCall(
                    name="Bash",
                    input={"command": "aws s3 ls s3://my-long-bucket-name-x"},
                    result="permission denied for my-long-bucket-name-x",
                ),
            ),
        )

        hit = finish_review.denied_unretried(turn)

        assert hit is not None
        assert finish_review.decide(turn).action == "block"

    def test_allows_when_the_same_target_was_retried_another_way(self):
        turn = _turn(
            "권한이 없어 확인하지 못했다.",
            tool_calls=(
                ToolCall(
                    name="Bash",
                    input={"command": "aws s3 ls s3://my-long-bucket-name-x --profile a"},
                    result="permission denied for my-long-bucket-name-x",
                ),
                ToolCall(
                    name="Bash",
                    input={"command": "aws s3 ls s3://my-long-bucket-name-x --profile b"},
                    result="ok: file.csv",
                ),
            ),
        )

        assert finish_review.denied_unretried(turn) is None

    def test_blocks_when_codex_patch_retry_is_denied_again(self):
        turn = _turn(
            "재시도했지만 반영되지 않았습니다. 쓰기가 계속 차단됐습니다.",
            tool_calls=(
                ToolCall(
                    name="Edit",
                    input={"path": "/repo/src/finish_review.py"},
                    result=("patch rejected: writing is blocked by read-only sandbox; "
                            "rejected by user approval settings"),
                ),
                ToolCall(
                    name="Edit",
                    input={"path": "/repo/src/finish_review.py"},
                    result=("patch rejected: writing is blocked by read-only sandbox; "
                            "rejected by user approval settings"),
                ),
            ),
        )

        assert finish_review.denied_unretried(turn) is not None
        assert finish_review.decide(turn).action == "block"

    def test_allows_when_codex_patch_retry_succeeds(self):
        turn = _turn(
            "첫 시도는 차단됐지만 다른 경로로 반영했습니다.",
            tool_calls=(
                ToolCall(
                    name="Edit",
                    input={"path": "/repo/src/finish_review.py"},
                    result=("patch rejected: writing is blocked by read-only sandbox; "
                            "rejected by user approval settings"),
                ),
                ToolCall(
                    name="Edit",
                    input={"path": "/repo/src/finish_review.py"},
                    result="Done!",
                ),
            ),
        )

        assert finish_review.denied_unretried(turn) is None


class TestVerify:
    def test_flags_a_fact_sentence_with_a_number_no_tool_result_supports(self):
        answer = (
            "이번 턴 조회와 원인 분석 결과를 처음부터 끝까지 자세히 정리해서 답한다. " * 10
            + "오늘 발생한 주문 지연 건수는 48291건이고 원인은 큐 적체 때문이다. "
            + "자세한 내용은 위 조회 결과를 참고한다."
        )
        turn = _turn(answer, tool_calls=(ToolCall(name="Bash", input={}, result="큐 상태는 정상이었다"),))

        hits = finish_review.unsupported_claims(turn)

        assert hits
        assert finish_review.decide(turn).action == "block"

    def test_allows_when_the_number_is_grounded_in_a_tool_result(self):
        answer = (
            "이번 턴 조회와 원인 분석 결과를 처음부터 끝까지 자세히 정리해서 답한다. " * 10
            + "오늘 발생한 주문 지연 건수는 48291건이고 원인은 큐 적체 때문이다. "
            + "자세한 내용은 위 조회 결과를 참고한다."
        )
        turn = _turn(answer, tool_calls=(ToolCall(name="Bash", input={}, result="지연 건수 48291, 큐 적체 확인"),))

        assert finish_review.unsupported_claims(turn) == []

    def test_allows_short_answers_without_running_the_check(self):
        turn = _turn("확인했고 특이사항 없다.")

        assert finish_review.unsupported_claims(turn) == []


_LONG_PREFIX = "이번 턴 조회 결과를 처음부터 끝까지 자세히 정리해서 답한다. " * 12


def _fake_runner(stdout: str = "", exc: Exception | None = None):
    calls: list[dict] = []

    def run(cmd, **kwargs):
        calls.append({"cmd": cmd, **kwargs})
        if exc is not None:
            raise exc
        import subprocess as _sp
        return _sp.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    run.calls = calls  # type: ignore[attr-defined]
    return run


#: The budget of a rewrite after one verify block.
_AFTER_VERIFY = RewriteBudget(spent=1, by_rule={"verify": 1})


class TestModelVerify:
    ANSWER = _LONG_PREFIX + "실패한 검증 코드는 모두 제가 낸 검증 코드이고 원인은 배포 설정 누락이다."

    def _turn(self):
        return _turn(self.ANSWER, tool_calls=(ToolCall(name="Bash", input={}, result="검증 실패 3건, 작성자 미상"),))

    def test_flags_a_numberless_claim_the_model_finds_unsupported(self):
        payload = json.dumps({"unsupported": [
            {"sentence": "실패한 검증 코드는 모두 제가 낸 검증 코드이고", "why": "작성자 근거 없음"}]},
            ensure_ascii=False)
        runner = _fake_runner(stdout="결과: " + payload)
        verifier = finish_review.ModelClaimVerifier(runner=runner, executable="claude", env={})
        turn = self._turn()

        assert finish_review.heuristic_claim_verifier(turn.answer, "검증 실패 3건") == []
        decision = finish_review.decide(turn, claim_verifier=verifier)

        assert decision.action == "block"
        assert decision.findings[0].name == "verify"
        assert "제가 낸 검증 코드" in decision.findings[0].detail
        assert verifier.status == "ok"
        call = runner.calls[0]
        assert call["cmd"][:4] == ["claude", "-p", "--model", "sonnet"]
        assert "검증 실패 3건" in call["input"] and call["env"][finish_review.VERIFY_NESTED_ENV] == "1"

    def test_model_failure_passes_and_records_status(self):
        import subprocess as _sp
        verifier = finish_review.ModelClaimVerifier(
            runner=_fake_runner(exc=_sp.TimeoutExpired("claude", 90)), executable="claude", env={})

        decision = finish_review.decide(self._turn(), claim_verifier=verifier)

        assert decision.action == "allow"
        assert verifier.status == "error:TimeoutExpired"

    def test_no_json_passes_without_heuristic_fallback(self):
        answer = _LONG_PREFIX + "오늘 지연 건수는 48291건이고 원인은 큐 적체 때문이다."
        turn = _turn(answer, tool_calls=(ToolCall(name="Bash", input={}, result="큐 정상"),))
        verifier = finish_review.ModelClaimVerifier(runner=_fake_runner(stdout="모름"), executable="claude", env={})

        assert finish_review.decide(turn, claim_verifier=verifier).action == "allow"
        assert verifier.status == "error:no_json"

    def test_past_max_blocks_same_claim_already_flagged_passes(self):
        payload = json.dumps({"unsupported": [{"sentence": "모두 제가 낸 검증 코드", "why": "x"}]}, ensure_ascii=False)
        runner = _fake_runner(stdout=payload)
        verifier = finish_review.ModelClaimVerifier(runner=runner, executable="claude", env={})

        # Past VERIFY_MAX_BLOCKS (1) a sentence flagged before does not block again.
        decision = finish_review.decide(
            self._turn(), claim_verifier=verifier, budget=RewriteBudget(limit=4, spent=1, by_rule={"verify": 1}),
            prior_flagged=frozenset({"모두 제가 낸 검증 코드"}))

        assert decision.action == "allow"
        assert len(runner.calls) == 1

    def test_past_max_blocks_new_unsupported_claim_still_blocks(self):
        claim = "이 IP는 11/08부터 기상청 API허브에서도 TCP 차단 중임"
        payload = json.dumps({"unsupported": [{"sentence": claim, "why": "메모 한 줄뿐"}]}, ensure_ascii=False)
        runner = _fake_runner(stdout=payload)
        verifier = finish_review.ModelClaimVerifier(runner=runner, executable="claude", env={})

        decision = finish_review.decide(
            self._turn(), claim_verifier=verifier, budget=RewriteBudget(limit=4, spent=1, by_rule={"verify": 1}),
            prior_flagged=frozenset({"다른 문장"}))

        assert decision.action == "block"
        assert finish_review.verify_claim_keys(decision) == {claim}

    def test_rewrite_check_skips_sentence_carried_over_from_blocked_draft(self):
        claim = "배정 경로별 건수는 **AI 제안 12건**, 셀프 3건임"
        payload = json.dumps({"unsupported": [{"sentence": claim, "why": "x"}]}, ensure_ascii=False)
        verifier = finish_review.ModelClaimVerifier(
            runner=_fake_runner(stdout=payload), executable="claude", env={})
        draft = finish_review.draft_key("앞 문장.\n- 배정 경로별 건수는 AI 제안 12건,\n  셀프 3건임\n")

        decision = finish_review.decide(
            self._turn(), claim_verifier=verifier, budget=_AFTER_VERIFY, prior_drafts=(draft,))

        assert decision.action == "allow"

    def test_rewrite_check_blocks_sentence_new_in_rewrite(self):
        claim = "재기동은 22:35 에 했고 반영을 확인했음"
        payload = json.dumps({"unsupported": [{"sentence": claim, "why": "x"}]}, ensure_ascii=False)
        verifier = finish_review.ModelClaimVerifier(
            runner=_fake_runner(stdout=payload), executable="claude", env={})

        decision = finish_review.decide(
            self._turn(), claim_verifier=verifier, budget=_AFTER_VERIFY,
            prior_drafts=(finish_review.draft_key("다른 초안 문장이다"),))

        assert decision.action == "block"

    def test_first_check_ignores_prior_drafts(self):
        claim = "배정 경로별 건수는 AI 제안 12건임"
        payload = json.dumps({"unsupported": [{"sentence": claim, "why": "x"}]}, ensure_ascii=False)
        verifier = finish_review.ModelClaimVerifier(
            runner=_fake_runner(stdout=payload), executable="claude", env={})

        decision = finish_review.decide(
            self._turn(), claim_verifier=verifier,
            prior_drafts=(finish_review.draft_key(claim),))

        assert decision.action == "block"

    def test_carried_over_ignores_short_keys(self):
        assert not finish_review.carried_over("0 (x)", (finish_review.draft_key("값은 0 이다"),))
        assert finish_review.carried_over(
            "- 원천은 DATAMART.ORDERS 임 (x)", (finish_review.draft_key("원천은 DATAMART.ORDERS 임"),))

    def test_stops_verifying_once_the_budget_is_spent(self):
        payload = json.dumps({"unsupported": [{"sentence": "모두 제가 낸 검증 코드", "why": "x"}]}, ensure_ascii=False)
        runner = _fake_runner(stdout=payload)
        verifier = finish_review.ModelClaimVerifier(runner=runner, executable="claude", env={})

        decision = finish_review.decide(
            self._turn(), claim_verifier=verifier, budget=RewriteBudget(spent=2, by_rule={"verify": 2}))

        assert decision.action == "allow"
        assert runner.calls == []

    def test_rewrite_after_first_block_is_verified_again(self):
        payload = json.dumps({"unsupported": [{"sentence": "모두 제가 낸 검증 코드", "why": "x"}]}, ensure_ascii=False)
        runner = _fake_runner(stdout=payload)
        verifier = finish_review.ModelClaimVerifier(runner=runner, executable="claude", env={})

        decision = finish_review.decide(self._turn(), claim_verifier=verifier, budget=_AFTER_VERIFY)

        assert decision.action == "block"
        assert len(runner.calls) == 1

    def test_short_answer_skips_the_model(self):
        runner = _fake_runner(stdout='{"unsupported": [{"sentence": "a", "why": "b"}]}')
        verifier = finish_review.ModelClaimVerifier(runner=runner, executable="claude", env={})
        turn = _turn("원인은 배포 설정 누락이고 모두 제가 낸 코드다.")

        assert finish_review.decide(turn, claim_verifier=verifier).action == "allow"
        assert runner.calls == []

    def test_skips_near_deadline(self):
        runner = _fake_runner(stdout='{"unsupported": [{"sentence": "a", "why": "b"}]}')
        verifier = finish_review.ModelClaimVerifier(runner=runner, executable="claude", env={})

        decision = finish_review.decide(self._turn(), claim_verifier=verifier, budget=RewriteBudget(seconds_left=300))

        assert decision.action == "allow" and runner.calls == []

    def test_nested_call_does_not_verify_itself(self):
        runner = _fake_runner(stdout='{"unsupported": [{"sentence": "a", "why": "b"}]}')
        verifier = finish_review.ModelClaimVerifier(
            runner=runner, executable="claude", env={finish_review.VERIFY_NESTED_ENV: "1"})

        assert finish_review.decide(self._turn(), claim_verifier=verifier).action == "allow"
        assert verifier.status == "skip_nested" and runner.calls == []

    def test_settings_default_on_and_can_be_turned_off(self):
        assert finish_review.resolve_verify_settings({}) == (True, "sonnet")
        assert finish_review.resolve_verify_settings({"SCA_FINISH_VERIFY": "0"})[0] is False
        assert finish_review.resolve_verify_settings({"SCA_FINISH_VERIFY_MODEL": "opus"}) == (True, "opus")

    def test_pick_evidence_prefers_results_sharing_answer_identifiers(self):
        filler = ["x" * 12000 for _ in range(12)]
        relevant = "billable_fee 갱신은 settle_job 이 한다"
        picked = finish_review.pick_evidence(
            "billable_fee 는 settle_job 이 갱신한다", [relevant, *filler], limit=50_000)

        assert relevant in picked
        assert len(picked) <= 50_000 + 20


class TestKnowledgeEvidence:
    """Code-table readings are not blocked when a knowledge file in the prompt carries the mapping."""

    KNOWLEDGE = (
        "# lastmile 코드표\n\n"
        "dispatch_policy 값 : 1 = MANUAL, 4 = LEGACY_AI, 7 = SMART_AI\n\n"
        "orders.status 값 : 1 = 접수, 4 = 배송완료, 9 = 취소\n"
    )
    CODE_TABLE_SENTENCE = "dispatch_policy 값 47 은 LEGACY_AI 이고 status 47 은 배송완료라는 뜻이다."

    def _answer(self, sentence: str) -> str:
        return _LONG_PREFIX + sentence

    def test_code_table_sentence_from_loaded_knowledge_is_not_blocked(self):
        knowledge = self.KNOWLEDGE.replace("4 = LEGACY_AI", "47 = LEGACY_AI").replace("4 = 배송완료", "47 = 배송완료")
        turn = _turn(
            self._answer(self.CODE_TABLE_SENTENCE),
            tool_calls=(ToolCall(name="Bash", input={}, result="dispatch_policy=47, status=47 인 주문 3건"),),
            knowledge=knowledge,
        )
        no_knowledge = _turn(
            self._answer("배차 정책 값 47 은 LEGACY_AI 를 뜻한다."),
            tool_calls=(ToolCall(name="Bash", input={}, result="주문 3건"),),
        )
        with_knowledge = _turn(
            self._answer("배차 정책 값 47 은 LEGACY_AI 를 뜻한다."),
            tool_calls=(ToolCall(name="Bash", input={}, result="주문 3건"),),
            knowledge=knowledge,
        )

        assert finish_review.unsupported_claims(turn) == []
        assert finish_review.unsupported_claims(no_knowledge)
        assert finish_review.unsupported_claims(with_knowledge) == []
        assert finish_review.decide(with_knowledge).action == "allow"

    def test_claim_in_neither_knowledge_nor_tool_results_still_blocks(self):
        turn = _turn(
            self._answer("오늘 배송완료 건수는 48291건이고 원인은 큐 적체 때문이다."),
            tool_calls=(ToolCall(name="Bash", input={}, result="주문 3건 조회"),),
            knowledge=self.KNOWLEDGE,
        )

        assert finish_review.unsupported_claims(turn)
        assert finish_review.decide(turn).action == "block"

    def test_model_verify_sees_knowledge_and_still_blocks_what_it_flags(self):
        claim = "오늘 배송완료 건수는 48291건이다"
        payload = json.dumps({"unsupported": [{"sentence": claim, "why": "조회에도 지식에도 없음"}]},
                             ensure_ascii=False)
        runner = _fake_runner(stdout=payload)
        verifier = finish_review.ModelClaimVerifier(runner=runner, executable="claude", env={})
        turn = _turn(
            self._answer(claim + "."),
            tool_calls=(ToolCall(name="Bash", input={}, result="주문 3건 조회"),),
            knowledge=self.KNOWLEDGE,
        )

        decision = finish_review.decide(turn, claim_verifier=verifier)

        prompt = runner.calls[0]["input"]
        assert "[이번 턴 지침에 실린 지식 파일]" in prompt
        assert "4 = LEGACY_AI" in prompt and "주문 3건 조회" in prompt
        assert "코드표" in finish_review._VERIFY_PROMPT
        assert decision.action == "block"

    def test_evidence_carries_tool_inputs(self):
        turn = _turn(self._answer("x"), tool_calls=(
            ToolCall(name="Edit", input={"file_path": "/w/deagent.json", "old_string": "a",
                                         "new_string": "operator_tools"}, result="ok"),
            ToolCall(name="Bash", input={"command": "launchctl kickstart -k gui/501/x"}, result=""),
        ))

        evidence = finish_review._turn_evidence(turn)

        assert "[이번 턴 도구 호출 입력]" in evidence
        assert "1. Edit file_path=/w/deagent.json" in evidence and "new_string=operator_tools" in evidence
        assert "2. Bash command=launchctl kickstart -k gui/501/x" in evidence
        assert "도구 호출 입력" in finish_review._VERIFY_PROMPT

    def test_tool_inputs_text_caps_length(self):
        calls = tuple(ToolCall(name="Bash", input={"command": "x" * 1000}) for _ in range(100))
        text = finish_review.tool_inputs_text(_turn("a", tool_calls=calls), limit=2000)

        assert len(text) < 2500 and "생략" in text

    def test_no_knowledge_leaves_evidence_unchanged(self):
        turn = _turn(self._answer("x"), tool_calls=(ToolCall(name="Bash", input={}, result="결과"),))

        assert "[이번 턴 지침에 실린 지식 파일]" not in finish_review._turn_evidence(turn)

    def test_pick_knowledge_keeps_paragraphs_sharing_answer_identifiers(self):
        relevant = "dispatch_policy 값 : 4 = LEGACY_AI"
        filler = "\n\n".join("y" * 5000 for _ in range(20))
        picked = finish_review.pick_knowledge(
            "dispatch_policy 4 는 LEGACY_AI 다", filler + "\n\n" + relevant, limit=20_000)

        assert relevant in picked
        assert len(picked) <= 20_000 + 20

    def test_read_knowledge_file(self, tmp_path):
        path = tmp_path / "k.md"
        path.write_text(self.KNOWLEDGE, encoding="utf-8")

        assert finish_review.read_knowledge_file({finish_review.KNOWLEDGE_FILE_ENV: str(path)}) == self.KNOWLEDGE
        assert finish_review.read_knowledge_file({}) == ""
        assert finish_review.read_knowledge_file(
            {finish_review.KNOWLEDGE_FILE_ENV: str(tmp_path / "missing.md")}) == ""


class TestVerifyBlockCap:
    def _turn(self):
        return TestModelVerify()._turn()

    def _verifier(self):
        payload = json.dumps({"unsupported": [{"sentence": "새 문장", "why": "x"}]}, ensure_ascii=False)
        runner = _fake_runner(stdout=payload)
        return finish_review.ModelClaimVerifier(runner=runner, executable="claude", env={}), runner

    def test_default_budget_is_two(self):
        assert finish_review.REWRITE_BUDGET == 2
        verifier, runner = self._verifier()

        spent = RewriteBudget(spent=2, by_rule={"verify": 2})
        decision = finish_review.decide(self._turn(), claim_verifier=verifier, budget=spent)

        assert decision.action == "allow" and runner.calls == []

    def test_env_raises_the_budget_and_the_verify_cap(self):
        env = {finish_review.VERIFY_MAX_BLOCKS_ENV: "4", finish_review.REWRITE_BUDGET_ENV: "4"}
        caps = finish_review.resolve_rule_caps(env)
        limit = finish_review.resolve_rewrite_budget(env)
        budget = RewriteBudget(limit=limit, spent=3, by_rule={"verify": 3}, caps=caps)
        verifier, runner = self._verifier()

        decision = finish_review.decide(self._turn(), claim_verifier=verifier, budget=budget)

        assert caps == {"verify": 4}
        assert decision.action == "block" and len(runner.calls) == 1

    def test_bad_env_value_falls_back_to_default(self):
        for raw in ("", "x", "-1"):
            assert finish_review.resolve_rule_caps({finish_review.VERIFY_MAX_BLOCKS_ENV: raw}) == {}
        assert finish_review.resolve_rule_caps({}) == {}

    def test_guidance_allows_dropping_unneeded_interpretation_but_not_ungrounded_facts(self):
        text = finish_review.guidance_for("verify", "문장")

        assert "주장을 줄이거나 다른 추측으로 바꾸는 것으로 조회를 대신하지 않는다" not in text
        assert "필요 없는 해석이나 부연이면 조회하지 않고 지운다" not in text
        assert text.index("로그로 조회해 확정한다") < text.index("지운다")
        assert "질문에 필요 없는 해석이나 부연만 지운다" in text
        assert "근거 없는 사실 단정을 남겨도 된다는 뜻이 아니다" in text


class TestAllow:
    def test_decide_allows_a_clean_completed_turn(self):
        turn = _turn(
            "조회를 마쳤다. 오늘 지연 건수는 12건이고 모두 큐 적체 때문이었다. "
            "원인은 재시작 직후 몰린 재처리 큐였다.",
            tool_calls=(ToolCall(name="Bash", input={}, result="지연 12건, 재처리 큐 적체"),),
        )

        decision = finish_review.decide(turn)

        assert decision.action == "allow"
        assert decision.findings == ()
        assert decision.to_hook_json() == {}


class TestDecideReleaseRules:
    def test_releases_when_turn_deadline_is_too_close(self):
        turn = _turn("원하시면 이어서 확인해 볼게요")

        decision = finish_review.decide(turn, budget=RewriteBudget(seconds_left=10, release_sec=240))

        assert decision.action == "release"

    def test_releases_after_max_blocks_reached(self):
        turn = _turn("원하시면 이어서 확인해 볼게요")

        decision = finish_review.decide(turn, budget=RewriteBudget(limit=2, spent=2))

        assert decision.action == "release"

    def test_blocks_within_budget(self):
        turn = _turn("원하시면 이어서 확인해 볼게요")

        decision = finish_review.decide(turn, budget=RewriteBudget(limit=2, seconds_left=1000))

        assert decision.action == "block"
        reason = decision.to_hook_json()["reason"]
        assert "원하시면" in reason

    def test_allows_when_transcript_is_missing(self):
        """A turn run with --no-session-persistence, like a DM notice, has no transcript.
        Reviewing without readable evidence would block even answers whose lookup
        succeeded, so it is skipped."""
        turn = _turn("원하시면 이어서 확인해 볼게요", has_transcript=False)

        assert finish_review.decide(turn).action == "allow"


class TestTimeLeft:
    def test_reads_monotonic_deadline_first(self):
        left = finish_review.time_left({"TURN_DEADLINE_MONO": "100", "TURN_DEADLINE": "9999999999"}, now_monotonic=40)

        assert left == 60

    def test_falls_back_to_wall_clock_deadline(self):
        left = finish_review.time_left({"TURN_DEADLINE": "1000"}, now_wall=400)

        assert left == 600

    def test_none_when_neither_deadline_is_set(self):
        assert finish_review.time_left({}) is None


class TestExtensionPoint:
    """Where a profile plugin adds domain judgments such as lastmile code/Snowflake.

    This module holds only shared judgments; domain rules are added by a separate
    module (a profile plugin) through JudgmentRegistry.register().
    """

    def test_a_plugin_can_register_a_domain_rule_without_editing_this_module(self):
        registry = JudgmentRegistry()
        registry.register(
            "lastmile_code_unchecked",
            check=lambda turn: "코드 158" if "158" in turn.answer else None,
            guidance=lambda hit: f"{hit} 를 lastmile enum 과 대조한다.",
        )
        turn = _turn("코드 158 의 뜻은 확인하지 못했다.")

        findings = registry.evaluate(turn)

        assert len(findings) == 1
        assert findings[0].name == "lastmile_code_unchecked"

    def test_default_registry_has_exactly_the_common_judgments(self):
        assert set(finish_review.default_registry.names()) == {
            "advisor_skipped",
            "gave_up",
            "not_opened",
            "stopped_unfinished",
            "absence_unopened",
            "offer",
            "redundant_approval",
            "handoff",
            "left_pending",
            "deferred",
            "ledger_unworked",
            "denied_unretried",
            "fix_unverified",
            "code_first",
            "named_turn",
            "retired_name",
            "position_ref",
            "refers_prior",
            "unable_unlooked",
            "verify",
            "causal_chain",
        } | {"ask_before_search", "barrier_stop", "done_without_evidence"}

    def test_registering_on_default_registry_is_seen_by_decide(self):
        try:
            finish_review.default_registry.register(
                "always_fires", check=lambda turn: "x", guidance=lambda hit: "항상 막힘",
            )
            turn = _turn("아무 문제 없는 평범한 답이다.")

            assert finish_review.decide(turn).action == "block"
        finally:
            finish_review.default_registry.unregister("always_fires")

        turn = _turn("아무 문제 없는 평범한 답이다.")
        assert finish_review.decide(turn).action == "allow"


class TestStopDecisionHookJson:
    def test_block_emits_claude_code_stop_hook_protocol(self):
        finding = finish_review.Finding(name="offer", detail="x", guidance="고쳐라")
        decision = StopDecision(action="block", findings=(finding,))

        assert decision.to_hook_json() == {
            "decision": "block",
            "reason": "고쳐라. 답 끝의 표식과 WATCH 판정 줄은 그대로 둔다.",
        }

    @pytest.mark.parametrize("action", ["allow", "release"])
    def test_allow_and_release_emit_nothing(self, action):
        decision = StopDecision(action=action)

        assert decision.to_hook_json() == {}


def test_run_killable_returns_on_timeout_even_with_lingering_child():
    import subprocess as sp
    import time
    started = time.monotonic()
    with contextlib.suppress(sp.TimeoutExpired):
        finish_review._run_killable(
            ["sh", "-c", "sleep 30 & sleep 30"], input="", capture_output=True,
            text=True, timeout=0.3, env=None)
    assert time.monotonic() - started < 10


def test_spent_gave_up_does_not_skip_verify_on_rewrite():
    # One lookup this turn, so unable_unlooked (zero calls) stays out of the way.
    turn = _turn(
        "현재 사용량은 확인하지 못했습니다. " + "주간 한도 사용 12% 입니다. " * 40,
        tool_calls=(ToolCall(name="Bash", input={"command": "usage"}, result="ok"),),
    )
    calls = []

    def verifier(answer, evidence):
        calls.append(1)
        return ["주간 한도 사용 1% (근거 없음)"]

    d = finish_review.decide(turn, budget=RewriteBudget(spent=1, by_rule={"gave_up": 1}), claim_verifier=verifier)
    assert calls and d.action == "block" and d.findings[0].name == "verify"


def test_hard_cap_one_lets_the_rewrite_through_without_a_check():
    # SCA_FINISH_VERIFY_MAX_BLOCKS=1 on owner turns.
    calls: list[str] = []

    def verifier(answer, evidence):
        calls.append(answer)
        return ["근거 없는 문장이 있다 (조회 없음)"]

    answer = "조회 결과 정산 건수는 1,234건이고 원인은 배치 지연이다. " * 12
    turn = _turn(answer, has_transcript=True)
    caps = finish_review.resolve_rule_caps({"SCA_FINISH_VERIFY_MAX_BLOCKS": "1"})
    first = finish_review.decide(turn, claim_verifier=verifier, budget=RewriteBudget(caps=caps))
    second = finish_review.decide(turn, claim_verifier=verifier, budget=RewriteBudget(caps=caps).after(first))
    assert first.action == "block" and second.action == "allow"
    assert len(calls) == 1
    assert caps == {"verify": 1}


def test_owner_cap_counts_only_verify_blocks():
    calls: list[str] = []

    def verifier(answer, evidence):
        calls.append(answer)
        return ["intake ack 지연 기본은 12초 (설정값 미조회)"]

    answer = "조회 결과 정산 건수는 1,234건이고 원인은 배치 지연이다. " * 12
    turn = _turn(answer, tool_calls=(ToolCall(name="Bash", input={"command": "grep"}, result="ok"),))
    d = finish_review.decide(
        turn, claim_verifier=verifier, budget=RewriteBudget(spent=1, by_rule={"offer": 1}, caps={"verify": 1}))
    assert calls and d.action == "block" and d.findings[0].name == "verify"
    spent = finish_review.decide(
        turn, claim_verifier=verifier,
        budget=RewriteBudget(limit=3, spent=2, by_rule={"offer": 1, "verify": 1}, caps={"verify": 1}))
    assert spent.action == "allow" and len(calls) == 1
