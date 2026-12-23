"""PreToolUse agent_schema_guard: investigator calls need target, stop_condition and output_format."""

from __future__ import annotations

import json
from typing import Any

import pytest

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import agent_schema_guard

FULL = {"target": "channels.json", "stop_condition": "찾으면 멈춘다", "output_format": "값 한 줄"}


def _check(subagent: str, tool_input: dict[str, Any], **data: Any) -> hookkit.GuardResult | None:
    payload = {
        "tool_name": "Agent",
        "tool_input": {"subagent_type": subagent, "prompt": "조사", **tool_input},
        **data,
    }
    return agent_schema_guard.check(hookkit.Call(payload, {}))


@pytest.mark.parametrize("worker", ["probe", "analyst", "lookup"])
def test_call_with_all_fields_passes(worker: str) -> None:
    assert _check(worker, FULL) is None


@pytest.mark.parametrize("missing", agent_schema_guard.REQUIRED_FIELDS)
def test_call_missing_a_field_is_denied_on_the_first_call(missing: str) -> None:
    result = _check("probe", {k: v for k, v in FULL.items() if k != missing})
    assert result is not None and result.deny.startswith(agent_schema_guard.MARKER)
    assert result.match == missing
    payload = json.loads(result.deny[result.deny.index("{") :])
    assert payload["missing"] == [missing] and payload["error"] == "missing_required_fields"


def test_blank_values_count_as_missing() -> None:
    result = _check("probe", {**FULL, "target": "  "})
    assert result is not None and result.match == "target"


def test_labelled_prompt_lines_satisfy_the_fields() -> None:
    prompt = "target: a.py\nstop_condition: 찾으면 멈춘다\n- output_format: 한 줄"
    assert _check("probe", {"prompt": prompt}) is None


@pytest.mark.parametrize("worker", ["handoff", "coder", "planner"])
def test_other_workers_are_not_judged(worker: str) -> None:
    assert _check(worker, {}) is None


def test_subagent_and_non_agent_calls_are_not_judged() -> None:
    assert _check("probe", {}, agent_id="a1") is None
    assert _check("probe", {}, tool_name="Read") is None


def test_delegation_note_lists_guard_required_fields():
    from pathlib import Path

    import slack_cli_agent
    from slack_cli_agent.guard.pretool import agent_schema_guard as g

    note = (Path(slack_cli_agent.__file__).parent / "assets/prompts/flow_delegation_note.md").read_text("utf-8")
    assert g.LABEL_EXAMPLE in note
    assert all(f"{f}:" in note for f in g.REQUIRED_FIELDS)
    assert g.LABEL_EXAMPLE in g.reason(["target"])


def test_denial_carries_a_template_for_exactly_the_missing_fields() -> None:
    result = _check("probe", {"prompt": "신지 봇의 멘션 경로를 조사해 줘"})
    assert result is not None and result.match == "target,stop_condition,output_format"
    payload = json.loads(result.deny[result.deny.index("{") :])
    assert payload["template"] == [agent_schema_guard.TEMPLATE_LINES[f] for f in agent_schema_guard.REQUIRED_FIELDS]
    assert all(line in result.deny for line in agent_schema_guard.TEMPLATE_LINES.values())

    partial = _check("probe", {**FULL, "stop_condition": ""})
    assert partial is not None and json.loads(partial.deny[partial.deny.index("{") :])["template"] == [
        agent_schema_guard.TEMPLATE_LINES["stop_condition"]
    ]


def test_second_call_filled_from_the_template_passes() -> None:
    first = _check("analyst", {"prompt": "멘션 경로 조사"})
    assert first is not None
    filled = "멘션 경로 조사\n" + "\n".join(
        line.replace("<", "").replace(">", "") for line in agent_schema_guard.TEMPLATE_LINES.values()
    )
    assert _check("analyst", {"prompt": filled}) is None


def test_unfilled_template_placeholders_do_not_count() -> None:
    prompt = "\n".join(agent_schema_guard.TEMPLATE_LINES.values())
    result = _check("probe", {"prompt": prompt})
    assert result is not None and result.match == "target,stop_condition,output_format"


KOREAN_BRIEF = (
    "범위: `modelUsage` / 목표: 이번 턴의 실제 modelUsage 모델명을 확인한다 / 금지: 외부 쓰기 금지 / "
    "반환: 모델명 한 줄 / 조회: 범위의 파일 경로(알면 :줄 범위)나 검색어만 읽고, "
    "반환 항목을 찾으면 멈춘다. 조회 5회 이내"
)


def test_korean_brief_template_passes() -> None:
    assert _check("probe", {"prompt": KOREAN_BRIEF}) is None


def test_korean_brief_without_return_lists_only_output_format() -> None:
    prompt = KOREAN_BRIEF.replace("반환: 모델명 한 줄 / ", "").replace("반환 항목을", "항목을")
    result = _check("probe", {"prompt": prompt})
    assert result is not None and result.match == "output_format"


def test_korean_label_with_placeholder_value_is_missing() -> None:
    result = _check("probe", {"prompt": "범위: <경로> / 반환: <형식> / 조회: 찾으면 멈춘다"})
    assert result is not None and result.match == "target,output_format"


def test_english_field_lines_still_pass_inline() -> None:
    assert _check("probe", {"prompt": "target: a.py / stop_condition: 5회 이내 / output_format: 한 줄"}) is None


def _template_lines() -> list[str]:
    from pathlib import Path

    import slack_cli_agent

    note = (Path(slack_cli_agent.__file__).parent / "assets/prompts/flow_delegation_note.md").read_text("utf-8")
    line = next(ln for ln in note.splitlines() if "범위 : <" in ln)
    return line[line.index("범위 : <") :].split(" / ")


def test_template_has_all_three_fields_and_placeholders_alone_fail() -> None:
    lines = _template_lines()
    labels = [ln.split(" :")[0] for ln in lines]
    assert {"범위", "반환 형식", "종료 기한"} <= set(labels)
    assert agent_schema_guard.missing_fields({"prompt": "\n".join(lines)}) == list(agent_schema_guard.REQUIRED_FIELDS)


def test_filled_template_passes_on_the_first_call() -> None:
    filled = [
        "범위 : src/a.py:10-40",
        "목표 : 원인 확인",
        "금지 조건 : 외부 쓰기 금지",
        "반환 형식 : 결론 한 줄, 근거 위치",
        "종료 기한 : 찾으면 멈춘다. 조회 5회 이내",
    ]
    assert _check("probe", {"prompt": "\n".join(filled)}) is None


def test_observed_denied_form_with_space_before_colon_only_lacks_output_format() -> None:
    prompt = (
        "범위 : src/a.py:10-40\n목표 : 원인\n방법 : grep 'x' src/a.py\n"
        "금지 조건 : 쓰기 금지\n종료 기한 : 찾으면 멈춘다"
    )
    result = _check("probe", {"prompt": prompt})
    assert result is not None and result.match == "output_format"
    assert _check("probe", {"prompt": prompt + "\n반환 형식 : 결론 한 줄"}) is None


def test_filled_template_also_passes_brief_guard() -> None:
    from slack_cli_agent.guard.pretool import brief_guard

    prompt = "범위 : src/a.py:10-40\n반환 형식 : 결론 한 줄\n종료 기한 : 찾으면 멈춘다. 조회 5회 이내"
    assert brief_guard.missing_parts(prompt) == []


ANALYST_PAREN_LABEL = """범위 : 원문 docs/prompting.txt 와 docs/blog.txt, 설정 config/channels.json.
목표 : 공식 권장과 이 봇의 현재 설정이 어디서 맞고 어긋나는지 찾는다.
금지 : 파일 수정, 비밀값 출력.
종료 조건 : 원문 두 개를 끝까지 읽고 설정 파일을 대조하면 멈춘다. 도구 15회, 8분 이내.
반환 형식 (항목당 한 줄, 영향 큰 순 6개 이내) : 권장 원문 | 현재 설정 값과 파일:줄 | 맞음·어긋남.
"""
PROBE_BARE_RETURN = """범위: 세션 기록 jsonl 과 state 디렉터리의 로그. 기간은 지난 7일. 홈 전체는 훑지 않는다.
목표: 최근 작업에서 외부 모델을 실제로 호출했는지 판정한다.
금지: 쓰기, 재기동, 외부 발송 금지.
반환(항목당 한 줄): 일자별 호출 건수와 성공·실패 / 호출마다 시각과 용도 / 집계 정의 / 실패한 조회.
종료 조건: 위 항목이 채워지면 멈춘다. 조회 15회 이내, 5분 이내.
"""
ANALYST_SCOPE_RETURN = """범위: skills/gemini/SKILL.md, config/profile.json. 검색어: gemini, agy.
목표: 규칙이 어디에 어떤 조건으로 적혀 있는지 확인한다.
반환(항목당 한 줄): 규칙이 적힌 파일:줄과 원문 / 설치 여부와 버전 / 실패한 조회.
종료 조건: 위 항목이 채워지면 멈춘다. 조회 10회 이내.
"""
VAULT_BRIEF = "담을 것: 결론 한 줄. 출처: 대화 기록. 저장 위치는 Topics 아래."


@pytest.mark.parametrize(
    ("worker", "brief"),
    [("analyst", ANALYST_PAREN_LABEL), ("probe", PROBE_BARE_RETURN), ("analyst", ANALYST_SCOPE_RETURN)],
)
def test_observed_briefs_with_return_label_variants_pass(worker: str, brief: str) -> None:
    assert agent_schema_guard.missing_fields({"subagent_type": worker, "prompt": brief}) == []
    assert _check(worker, {"prompt": brief}) is None


@pytest.mark.parametrize(
    ("worker", "brief"),
    [("analyst", ANALYST_PAREN_LABEL), ("probe", PROBE_BARE_RETURN), ("analyst", ANALYST_SCOPE_RETURN)],
)
def test_observed_briefs_without_the_return_line_are_still_denied(worker: str, brief: str) -> None:
    kept = [line for line in brief.splitlines() if not line.startswith("반환")]
    result = _check(worker, {"prompt": "\n".join(kept)})
    assert result is not None and result.match == "output_format"


def test_vault_worker_is_outside_the_guard() -> None:
    assert _check("vault", {"prompt": VAULT_BRIEF}) is None


def test_paren_note_must_still_be_followed_by_a_value() -> None:
    brief = ANALYST_PAREN_LABEL.replace("맞음·어긋남.", "").replace(" 권장 원문 | 현재 설정 값과 파일:줄 | ", "")
    assert agent_schema_guard.missing_fields({"subagent_type": "analyst", "prompt": brief}) == ["output_format"]


@pytest.mark.parametrize("label", ["조회 대상", "대상"])
def test_target_label_named_by_the_brief_guard_denial_passes(label: str) -> None:
    prompt = f"{label}: /tmp/work 바로 아래 항목 목록\n반환 형식: 파일 수 한 줄\n종료 조건: 값을 얻으면 멈춘다"
    assert _check("lookup", {"prompt": prompt}) is None


NUMBERED_COLON = """① 조회 대상
- 저장소 /tmp/repo : `git log -3`
② 종료 조건 : 두 건의 반영 여부가 나오면 멈춤. 조회 15회 이내.
③ 출력 형식 : 항목당 한 줄
- 선정 2개 : 번호, 머지 커밋
"""
NUMBERED_HEADERS = """목표: 운영 반영 여부를 판정한다.

① 조회 대상
- /tmp/state/worker.boot.json 의 head, started_at

② 종료 조건
- 조회 8회 이내.

③ 기대 출력 형식 (항목당 한 줄)
- worker: head 값 | started_at
"""
BARE_OUTPUT = "대상 : /tmp/repo\n종료 조건: 값을 얻으면 멈춘다\n출력: 프로세스당 한 줄."
OUTPUT_FORMAT_LINE = "대상 : /tmp/repo\n종료 조건: 값을 얻으면 멈춘다\n출력 형식 : 커밋당 제목 한 줄씩."


@pytest.mark.parametrize("brief", [NUMBERED_COLON, NUMBERED_HEADERS, BARE_OUTPUT, OUTPUT_FORMAT_LINE])
def test_observed_numbered_and_output_labels_pass(brief: str) -> None:
    assert agent_schema_guard.missing_fields({"subagent_type": "analyst", "prompt": brief}) == []


@pytest.mark.parametrize(
    "brief",
    [
        "① 조회 대상\n② 종료 조건 : 찾으면 멈춘다\n③ 출력 형식",
        "① 조회 대상\n- <파일 경로>\n② 종료 조건 : 찾으면 멈춘다\n③ 출력 형식\n\n- <결론>",
        "① 조회 대상\n\n② 종료 조건 : 찾으면 멈춘다\n③ 출력 형식 : <결론>",
    ],
)
def test_numbered_header_without_a_value_is_still_missing(brief: str) -> None:
    missing = agent_schema_guard.missing_fields({"subagent_type": "analyst", "prompt": brief})
    assert missing == ["target", "output_format"]


def test_label_after_a_sentence_end_passes() -> None:
    prompt = "범위: Bash 한 번. 목표: 시각 확인. 종료 조건: 얻으면 멈춘다. 반환: 시각 한 줄."
    assert agent_schema_guard.missing_fields({"subagent_type": "probe", "prompt": prompt}) == []


_NO_RETURN = "범위: `modelUsage` / 종료: 찾으면 멈춘다 / "
_STOP_ONLY = "\n종료 조건: 확인되면 멈춘다."


@pytest.mark.parametrize(
    "sentence",
    [
        "원문을 그대로 인용해 돌려줘.",
        "PR 당 한 줄로 돌려 줘.",
        "결과는 표로 정리해 돌려주세요.",
        "실패한 파일 목록을 반환해라.",
        "src/a.py:10-40 을 읽고 켜짐 여부만 알려줘.",
        "모델명과 호출 건수를 보고해.",
        "각 PR 의 번호와 상태를 항목당 한 줄씩 반환한다.",
    ],
)
def test_unlabelled_return_sentence_counts_as_output_format(sentence: str) -> None:
    assert agent_schema_guard.missing_fields({"prompt": _NO_RETURN + sentence}) == []


@pytest.mark.parametrize(
    "sentence",
    [
        "원인을 확인해서 돌려줘.",
        "알아보고 알려줘.",
        "이 함수가 목록을 돌려주는지 확인한다.",
        "이 함수는 None 을 반환한다.",
        "목록을 읽는다. 끝나면 돌려줘.",
        "목록을 만들지 말고 확인만 해.",
        "<형식: 한 줄>로 돌려줘.",
    ],
)
def test_sentence_without_a_stated_shape_is_not_an_output_format(sentence: str) -> None:
    assert agent_schema_guard.missing_fields({"prompt": _NO_RETURN + sentence}) == ["output_format"]


@pytest.mark.parametrize(
    "lookup",
    [
        "조회: (1) gh pr list --state merged --limit 20 --json number,mergedAt",
        "gh pr view 12 --json state 로 확인",
        "확인 방법: gh run list --limit 5",
        "git log --oneline -3 을 실행",
        "`gh api repos/o/r/pulls` 를 읽는다",
    ],
)
def test_read_command_counts_as_target(lookup: str) -> None:
    prompt = f"{lookup}\n반환: 한 줄{_STOP_ONLY}"
    assert agent_schema_guard.missing_fields({"prompt": prompt}) == []


@pytest.mark.parametrize(
    "lookup",
    [
        "gh 로 PR 상태를 확인한다",
        "git 기록을 훑는다",
        "github pr list 화면을 본다",
        "금지: git log, gh pr list 실행",
        "gh pr merge 12 를 실행",
    ],
)
def test_prose_about_a_tool_is_not_a_target(lookup: str) -> None:
    prompt = f"{lookup}\n반환: 한 줄{_STOP_ONLY}"
    assert agent_schema_guard.missing_fields({"prompt": prompt}) == ["target"]
