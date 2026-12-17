"""Detecting a promise posted without a WATCH tag, with quotes and code blocks masked out."""

from __future__ import annotations

from pathlib import Path

import pytest

from slack_cli_agent.guard.base import GuardContext
from slack_cli_agent.guard.watch import (
    PROMISE_WITHOUT_WATCH_RE,
    WatchPromiseGuard,
    promise_search,
    promise_without_watch_prompt,
)
from slack_cli_agent.prompt.sections import SILENT_MARK
from tests.unit.test_pipeline import build_pipeline, fail_response, make_ctx, ok_response

CASES = [
    ("배포 반영 대기 중입니다. 완료되면 이어서 재실행하고 보고할게요.", True),
    ("재실행 완료를 백그라운드로 지켜보는 중입니다. 끝나면 결과와 함께 다시 보고할게요.", True),
    ("백그라운드로 확인 중입니다. 완료되면 결과와 함께 보고할게요.", True),
    # Sentences the earlier pattern let through
    ("코덱스 재검토가 돌고 있습니다. 결과가 나오면 확인해 올리겠습니다", True),
    (("결과가 나오는 대로 두 안이 각각 몇 건을 해소하고 몇 건 얼마를 남기는지 "
      "표로 올리겠습니다."), True),
    ("두 세션 결과가 나오는 대로 각각 올리겠습니다.", True),
    ("회신이 들어오는 대로 블로커를 정리해 올리겠습니다.", True),
    ("결과가 나오면 단계별 결과와 차액 대조 표를 올리겠습니다.", True),
    (("재기동 끝나면 아무 말이나 한마디 주시면 그 턴에 교체까지 끝내고 "
      "결과를 올리겠습니다."), True),
    ("이후 조사와 대조 작업도 codex 워커 위주로 나눠 돌리겠습니다.", True),
    ("앞으로 나머지 항목도 이어서 진행하겠습니다.", True),
    ("PR 생성까지 완료했습니다.", False),
    ("이후 단계는 승인 후에 정합니다.", False),
    ("머지 확인했습니다.", False),
    ("추가 확인은 재요청 필요.", False),
    ("착수하실 거면 상태를 진행 중으로 올리고 워크플로 이식부터 진행하겠습니다.", False),
    ("수정과 재기동까지 진행할지 말씀 주시면 그때 실행하겠습니다.", False),
    # Reporting that work was delegated is not itself a promise
    ("하위 세션 pid 72584 로 실행을 시작했습니다. 지라에 코멘트를 남기도록 지시했습니다.", False),
]


@pytest.mark.parametrize(("text", "want"), CASES)
def test_empty_promise_verdict(text: str, want: bool) -> None:
    assert bool(PROMISE_WITHOUT_WATCH_RE.search(text)) is want
    assert bool(promise_search(text)) is want


def test_it_does_not_match_across_line_breaks() -> None:
    assert promise_search("작업이 끝나면\n\n다음 단계 보고서 형식은 아래와 같습니다.") is None


def test_everyday_expression_in_quote_line_is_not_a_promise() -> None:
    assert promise_search("> 이야기가 나오면 먼저 말씀 주셔도 좋고\n본문") is None


def test_phrase_in_code_block_is_not_a_promise() -> None:
    body = "예시입니다.\n```\n끝나면 보고하겠습니다\n```\n이상입니다."
    assert promise_search(body) is None


def test_promise_in_body_is_caught_as_is() -> None:
    assert promise_search("결과가 나오면 말씀드릴게요") is not None


def test_answer_with_quote_is_not_rerequested() -> None:
    """The quoted line uses wording the unmasked regex matches, so a missing mask fails here."""
    body = "시뮬레이션 예시입니다.\n> 끝나면 보고하겠습니다\n위 문장은 고객 발화입니다."
    result = WatchPromiseGuard().apply(body, GuardContext())
    assert result.rerun is None
    assert result.body == body


def test_on_retry_failure_cuts_at_body_promise_after_quote() -> None:
    """Cutting at the quoted phrase would drop the whole body after the quote."""
    body = (
        "> 끝나면 보고하겠습니다\n"
        "위 인용은 예시입니다.\n"
        "재실행이 끝나면 다시 보고하겠습니다."
    )
    result = WatchPromiseGuard().apply(body, GuardContext(is_rewrite_retry=True))
    assert result.body == (
        "> 끝나면 보고하겠습니다\n위 인용은 예시입니다.\n재실행이\n\n"
        "추가 확인은 재요청 필요."
    )


def test_the_correction_prompt() -> None:
    out = promise_without_watch_prompt("완료되면 결과와 함께 보고할게요.")
    assert "완료되면 결과와 함께 보고할게요." in out
    assert "[[WATCH:" in out
    assert "권유 문장을" in out
    assert "새로 지어내지 않는다" in out


PROMISE_BODY = "인용 예시입니다.\n> 끝나면 보고하겠습니다\n재실행을 걸었습니다. 끝나면 다시 보고하겠습니다."
CUT_BODY = "인용 예시입니다.\n> 끝나면 보고하겠습니다\n재실행을 걸었습니다.\n\n추가 확인은 재요청 필요."


@pytest.mark.parametrize(
    "rerun",
    [fail_response("timeout"), ok_response(body=f"{SILENT_MARK} 답할 것이 없습니다")],
    ids=["재작성_실패", "재작성_침묵"],
)
def test_a_failed_rewrite_cuts_at_the_promise_position(rerun, tmp_path: Path) -> None:
    """Even when the rewrite rerun fails or goes silent, an untagged promise must not be posted."""
    pipeline, deps = build_pipeline(
        responses=[ok_response(body=PROMISE_BODY), rerun],
        guards=[WatchPromiseGuard()],
        tmp_path=tmp_path,
    )
    outcome = pipeline.handle(make_ctx())

    assert outcome.ok is True
    assert len(deps["runner"].calls) == 2
    assert deps["publisher"].posted[0]["text"] == CUT_BODY


def test_does_not_remove_the_recipient_marker_below_the_watch_marker() -> None:
    """Stripping the watch tag also removed the RECIPIENT tag below it, so nothing was posted."""
    body = (
        "옵션만 정해 주시면 진행하겠습니다.\n\n[[ASK]]\n"
        "[[WATCH: jobs/exit6 파일이 생겼는지와 그 값, 착수 조건(B1) 충족 여부를 보고]]\n"
        "[[RECIPIENT:ASKER]]"
    )
    result = WatchPromiseGuard().apply(body, GuardContext())
    assert result.detail["watch_desc"] == "jobs/exit6 파일이 생겼는지와 그 값, 착수 조건(B1) 충족 여부를 보고"
    assert result.body == "옵션만 정해 주시면 진행하겠습니다.\n\n[[ASK]]\n[[RECIPIENT:ASKER]]"


def test_watch_marker_on_the_last_line_is_detached_as_is() -> None:
    body = "확인했습니다.\n[[WATCH@2026-11-12: dag x run y 상태]]"
    result = WatchPromiseGuard().apply(body, GuardContext())
    assert result.detail == {"watch_desc": "dag x run y 상태", "watch_due": "2026-11-12"}
    assert result.body == "확인했습니다."


def test_quoted_watch_marker_in_body_is_not_registered_as_watch() -> None:
    """A [[WATCH: ...]] quoted inside the body was registered as a real watch."""
    body = (
        "- 왜 표식이 사라졌나\n"
        "  - [[WATCH: ...]] 줄 아래에 표식이 하나 더 있으면, 마지막 줄의 ]] 까지 감시 내용으로 보고 함께 지움\n"
        "  - 첫 답 원문에 같은 치환을 돌려 재현함\n\n"
        "이번 턴에는 둘 다 고치지 않았습니다.\n\n[[NOWATCH]]\n[[RECIPIENT:ASKER]]"
    )
    result = WatchPromiseGuard().apply(body, GuardContext())
    assert "watch_desc" not in (result.detail or {})
    assert result.body.endswith("[[NOWATCH]]\n[[RECIPIENT:ASKER]]")


def test_does_not_register_a_watch_when_watch_and_nowatch_end_together() -> None:
    body = "확인했습니다.\n[[WATCH: dag x run y 상태]]\n[[NOWATCH]]\n[[RECIPIENT:ASKER]]"
    result = WatchPromiseGuard().apply(body, GuardContext())
    assert "watch_desc" not in result.detail
    assert result.detail["watch_conflict"] == "dag x run y 상태"
    assert result.body == "확인했습니다.\n[[NOWATCH]]\n[[RECIPIENT:ASKER]]"


def test_continue_option_is_offered_only_when_auto_resume_is_on() -> None:
    body = "남은 커밋과 푸시는 이어서 진행하겠습니다."
    off = WatchPromiseGuard().apply(body, GuardContext())
    on = WatchPromiseGuard(offer_continue=True).apply(body, GuardContext(is_owner=True, can_continue=True))
    assert off.rerun is not None and "[[CONTINUE]]" not in off.rerun.rewrite_prompt
    assert on.rerun is not None and "[[CONTINUE]]" in on.rerun.rewrite_prompt


def test_a_non_owner_turn_is_not_offered_continue_and_its_tag_does_not_settle_the_promise() -> None:
    body = "남은 커밋과 푸시는 이어서 진행하겠습니다."
    guard = WatchPromiseGuard(offer_continue=True)
    offered = guard.apply(body, GuardContext())
    assert offered.rerun is not None and "[[CONTINUE]]" not in offered.rerun.rewrite_prompt
    tagged = guard.apply(body + "\n[[CONTINUE]]", GuardContext(is_rewrite_retry=True))
    assert tagged.changed is True and tagged.body.endswith("추가 확인은 재요청 필요.")


def test_a_continue_tag_settles_the_promise_when_auto_resume_is_on() -> None:
    body = "남은 커밋과 푸시는 이어서 진행하겠습니다.\n[[CONTINUE]]"
    ctx = GuardContext(is_rewrite_retry=True, is_owner=True, can_continue=True)
    kept = WatchPromiseGuard(offer_continue=True).apply(body, ctx)
    assert kept.rerun is None and kept.changed is False
    cut = WatchPromiseGuard().apply(body, GuardContext(is_rewrite_retry=True))
    assert cut.changed is True


def test_prompt_counts_its_choices() -> None:
    from slack_cli_agent.guard.watch import promise_without_watch_prompt

    body = "남은 작업은 이어서 진행하겠습니다."
    assert "아래 둘 중 하나로" in promise_without_watch_prompt(body, offer_continue=False)
    assert "아래 셋 중 하나로" in promise_without_watch_prompt(body, offer_continue=True)


def test_an_owner_turn_that_cannot_queue_a_follow_up_is_not_offered_continue() -> None:
    body = "남은 작업은 이어서 진행하겠습니다."
    result = WatchPromiseGuard(offer_continue=True).apply(body, GuardContext(is_owner=True, can_continue=False))
    assert result.rerun is not None and "[[CONTINUE]]" not in result.rerun.rewrite_prompt
