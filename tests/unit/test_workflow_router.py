from __future__ import annotations

import pytest

from slack_cli_agent.routing import workflow_router
from slack_cli_agent.routing.workflow_router import (
    DEFAULT_WORKFLOW,
    ROUTER_VERSION,
    RouteDecision,
    ThreadContext,
    strip_prefix,
)

CALL_NAMES = ("신지",)
OTHER_BOTS = ("아스카", "레이", "마메치")


def route(text, *args, **kwargs):
    kwargs.setdefault("call_names", CALL_NAMES)
    kwargs.setdefault("other_bot_names", OTHER_BOTS)
    return workflow_router.route(text, *args, **kwargs)


def test_a_miss_is_the_deep_default_and_matched_false():
    d = route("이 함수가 왜 느린지 설명해 줘")
    assert d == RouteDecision(DEFAULT_WORKFLOW, ROUTER_VERSION, d.reason, False)
    assert d.workflow_id == "deep"
    assert d.reason == "no-rule"


@pytest.mark.parametrize("text", [
    "오늘 서울 날씨 알려줘",
    "지금 달러 환율이 얼마야",
    "오늘 주요 뉴스 알려줘",
    "웹 검색으로 이 라이브러리 최신 버전 찾아줘",
])
def test_external_realtime_info_is_web_lookup(text):
    d = route(text)
    assert d.workflow_id == "web-lookup"
    assert d.matched is True
    assert d.reason.startswith("rule:web-lookup:")


@pytest.mark.parametrize("text", [
    "신지 말투 지침 고쳐줘",
    "이 채널을 어드민 채널로 설정해",
    "소넷 모델로 변경해",
    "신지 재기동해",
    "페르소나 파일에 한 줄 추가해",
])
def test_own_config_edit_is_bot_maintenance(text):
    d = route(text)
    assert d.workflow_id == "bot-maintenance"
    assert d.reason.startswith("rule:bot-maintenance:")


@pytest.mark.parametrize("text", [
    "네가아는 내 이력서 10줄 요약",
    "내 과거 메일에서 스톡옵션 관련 자료가 있었니",
    "내 개발 성향을 정리해 줘",
    "애플 메모에서 내 철학을 더 뽑아내봐",
])
def test_question_needing_own_records_is_personal_deep(text):
    d = route(text)
    assert d.workflow_id == "personal-deep"
    assert d.reason.startswith("rule:personal-deep:")


def test_a_word_like_tomorrow_does_not_trigger_its_own_rule():
    assert route("내일 서울 날씨").workflow_id == "web-lookup"


def test_own_config_edit_takes_priority_over_weather_word():
    assert route("신지 날씨 기능 코드 고쳐줘").workflow_id == "bot-maintenance"


@pytest.mark.parametrize("prefix,expected", [
    ("!웹", "web-lookup"),
    ("!신지", "bot-maintenance"),
    ("!깊게", "deep"),
])
def test_an_explicit_prefix_takes_priority_over_the_rule(prefix, expected):
    d = route(f"{prefix} 신지 말투 지침 고쳐줘 오늘 날씨")
    assert d.workflow_id == expected
    assert d.matched is True
    assert d.reason == f"prefix:{prefix}"


def test_a_prefix_after_a_mention_is_also_recognized():
    assert route("<@U0C1WV8DRU1> !웹 코스피").workflow_id == "web-lookup"


def test_a_prefix_in_the_middle_of_a_sentence_is_ignored():
    assert route("이건 !웹 으로 보내지 마").reason != "prefix:!웹"


def test_bot_names_come_only_from_the_caller():
    bare = workflow_router.route("신지 프롬프트 수정해", call_names=(), other_bot_names=())
    assert bare.workflow_id != "bot-maintenance"
    assert workflow_router.route("!신지 이거").reason != "prefix:!신지"
    assert workflow_router.route("아스카가 대답안해").workflow_id != "bot-maintenance"
    assert workflow_router.route("봇이 대답안해").workflow_id == "bot-maintenance"


def test_the_reason_keeps_the_slot_form_so_it_reads_the_same_on_every_bot():
    one = route("신지 프롬프트 수정해").reason
    other = workflow_router.route("아스카 프롬프트 수정해", call_names=("아스카",)).reason
    assert one == other
    assert "신지" not in one and workflow_router.SELF_SLOT in one


def test_a_name_with_regex_characters_is_taken_literally():
    d = workflow_router.route("a.b 프롬프트 수정해", call_names=("a.b",))
    assert d.workflow_id == "bot-maintenance"
    assert workflow_router.route("axb 프롬프트 수정해", call_names=("a.b",)).workflow_id != "bot-maintenance"


def test_strip_prefix_strips_a_call_name_prefix_given_the_names():
    assert strip_prefix("!신지 이거", CALL_NAMES) == "이거"
    assert strip_prefix("!신지 이거") == "!신지 이거"


def test_strip_prefix_strips_the_prefix_and_surrounding_whitespace():
    assert strip_prefix("!웹  오늘 날씨") == "오늘 날씨"
    assert strip_prefix("<@U1> !깊게 이거") == "<@U1> 이거"
    assert strip_prefix("접두사 없음") == "접두사 없음"


def test_thread_followup_continues_previous_workflow_when_no_rule_hits():
    ctx = ThreadContext(has_prior_bot_reply=True, prior_workflow="web-lookup")
    d = route("아니 부산으로", thread=ctx)
    assert d.workflow_id == "web-lookup"
    assert d.matched is True
    assert d.reason == "thread-inherit:web-lookup"


def test_thread_followup_also_yields_to_rule_when_rule_hits():
    ctx = ThreadContext(has_prior_bot_reply=True, prior_workflow="web-lookup")
    assert route("신지 말투 지침 고쳐줘", thread=ctx).workflow_id == "bot-maintenance"


def test_when_the_previous_workflow_is_deep_it_does_not_continue_and_is_a_miss():
    ctx = ThreadContext(has_prior_bot_reply=True, prior_workflow="deep")
    d = route("그래서 이 구조가 왜 이렇게 설계됐는지 처음부터 차근차근 설명해 줘", thread=ctx)
    assert (d.workflow_id, d.matched, d.reason) == ("deep", False, "no-rule")


def test_channel_default_value_uses_only_the_injected_mapping():
    assert route("그냥 인사", channel_id="C1").matched is False
    d = route("그냥 인사", channel_id="C1", channel_defaults={"C1": "web-lookup"})
    assert (d.workflow_id, d.matched, d.reason) == ("web-lookup", True, "channel-default:C1")


def test_empty_sentence_is_no_hit():
    d = route("   ")
    assert (d.workflow_id, d.matched) == ("deep", False)


@pytest.mark.parametrize("text,expected", [
    ("캘린더 조회. 브리핑", "personal-deep"),
    ("이력서 초안을 보면 너무 짧지 않은가", "personal-deep"),
    ("커리어 관련 진행사항 브리핑", "personal-deep"),
    ("메일에 강의 일정 확인", "personal-deep"),
    ("모든 에이전트가 이모지 동시에 발생하는 문제 해결", "bot-maintenance"),
    ("아스카가 대답안해", "bot-maintenance"),
])
def test_v2_reinforcement_rule(text, expected):
    assert route(text).workflow_id == expected


def test_v2_career_file_inclusion_question_does_not_hit_the_own_record_rule():
    assert route("커리어 관련 포함되진않았지?").matched is False


def test_the_router_version_is_raised_when_rules_change():
    assert ROUTER_VERSION == "rule-v4"



_RESUMED = ThreadContext(has_prior_bot_reply=True)


@pytest.mark.parametrize("text", ["다시.", "진행하세요", "네가 시도한 도구는 무엇인가", "<@U123ABC> 적용해"])
def test_short_utterance_in_resumption_turn_is_followup(text):
    d = route(text, thread=_RESUMED)
    assert d.workflow_id == "followup"
    assert d.matched is True
    assert d.reason == "followup:short-resumed"


def test_short_is_not_followup_unless_resumption():
    assert route("다시.", thread=ThreadContext(has_prior_bot_reply=False)).workflow_id == "deep"
    assert route("다시.").workflow_id == "deep"


def test_followup_length_boundary():
    assert route("가" * 30, thread=_RESUMED).workflow_id == "followup"
    assert route("가" * 31, thread=_RESUMED).workflow_id == "deep"


def test_followup_excluded_if_url_included():
    assert route("이거 봐 https://a.b/c", thread=_RESUMED).workflow_id == "deep"


def test_followup_keyword_rule_and_prefix_take_priority():
    assert route("이력서 파일 가져와", thread=_RESUMED).workflow_id == "personal-deep"
    assert route("!웹 다시", thread=_RESUMED).workflow_id == "web-lookup"


def test_followup_after_thread_takeover():
    t = ThreadContext(has_prior_bot_reply=True, prior_workflow="web-lookup")
    assert route("다시.", thread=t).workflow_id == "web-lookup"
