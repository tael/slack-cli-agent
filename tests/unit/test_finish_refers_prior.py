from __future__ import annotations

from slack_cli_agent.guard.finish_review import Turn, refers_prior


def test_short_correction_pointing_at_an_unposted_answer_is_blocked() -> None:
    answer = "영상 내용 요약은 앞 답 그대로이고 정정은 두 가지임\n- 첫째 수치를 고침\n- 둘째 날짜를 고침"
    assert refers_prior(Turn(answer=answer)) == "앞 답"


def test_full_answer_with_a_long_body_passes() -> None:
    body = "영상은 배차 로직 변경을 다룬다. " + "본문 내용이 이어진다. " * 80
    answer = "앞 답에서 빠진 부분까지 합쳐 처음부터 정리함.\n" + body
    assert refers_prior(Turn(answer=answer)) is None
