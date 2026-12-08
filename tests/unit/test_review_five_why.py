"""A detail without a "## 5 Why" section passes; the default autopsy instruction has no such section."""

from __future__ import annotations

from slack_cli_agent.review.five_why import broken_five_why_prompt, check_five_why

continued_table = """## 5 Why
| 단계 | 물음 | 답 | 근거 |
|---|---|---|---|
| Why 1 | 왜 답변이 틀린 테이블을 안내했나 | 답변이 스키마 캐시 대신 기억으로 테이블을 골랐다 | 대화록 14:02 발화 |
| Why 2 | 왜 스키마 캐시 대신 기억으로 골랐나 | 지침에 캐시 조회 순서가 정해져 있지 않았다 | _도구지침.md 조회 절 |
| Why 3 | 왜 지침에 캐시 조회 순서가 없었나 | 프롬프트 조립 코드가 도구지침 절을 넣지 않았다 \
| sections.py build_tool_note |
| Why 4 | 왜 조립 코드가 그 절을 넣지 않았나 | build_tool_note 가 채널 모드 private 에서만 실행된다 \
| sections.py build_tool_note |
| Why 5 | 왜 private 모드에서만 실행되나 | mode_gate 조건이 이관 때 좁혀졌다 | settings.py mode_gate |

## 근본원인
settings.py 의 mode_gate 조건이 이관 때 좁혀져 다른 모드에서 도구지침이 빠진다.
"""

broken_table = """## 5 Why
| 단계 | 물음 | 답 | 근거 |
|---|---|---|---|
| Why 1 | 왜 답변이 틀렸나 | 답변이 틀렸다 | 대화록 |
| Why 2 | 왜 날씨가 흐렸나 | 구름이 많았다 | 미확인 |
| Why 3 | 왜 구름이 많았나 | 습도가 높았다 | 미확인 |

## 근본원인
알 수 없다.
"""


def test_connected_chain_passes() -> None:
    assert check_five_why(continued_table) == []


def test_no_5_why_section_means_no_check() -> None:
    """The default postmortem_note.md format has no 5 Why section; asking for a rewrite every time is wrong."""
    assert check_five_why("## 원인\n| 원인 | 근거 위치 |\n|---|---|\n| a | b |\n") == []


def test_points_out_a_broken_chain_item_by_item() -> None:
    bad = check_five_why(broken_table)
    assert any("다섯 단계" in b for b in bad)
    assert any("Why 1 의 답과 Why 2 의 물음이 이어지지 않는다" in b for b in bad)
    assert any("Why 1 의 답이 물음을 되풀이한다" in b for b in bad)


def test_points_out_empty_grounds_and_empty_answer() -> None:
    table = continued_table.replace("| sections.py build_tool_note |\n| Why 4", "|  |\n| Why 4", 1)
    bad = check_five_why(table)
    assert "Why 3 의 근거 칸이 비어 있다. 확인하지 못했으면 미확인이라 쓴다." in bad


def test_points_out_when_root_cause_does_not_summarize_why5() -> None:
    table = continued_table.split("## 근본원인")[0] + "## 근본원인\n답변이 기억으로 테이블을 골랐다.\n"
    bad = check_five_why(table)
    assert any("근본원인이 Why 5 를 정리하지 않는다" in b for b in bad)


def test_points_out_missing_root_cause_section() -> None:
    bad = check_five_why(continued_table.split("## 근본원인")[0])
    assert bad == ["`## 근본원인` 절이 없다."]


def test_a_rewrite_request_carries_the_items_and_divider() -> None:
    prompt = broken_five_why_prompt(["Why 2 의 근거 칸이 비어 있다."], "===상세===")
    assert "- Why 2 의 근거 칸이 비어 있다." in prompt
    assert "`===상세===` 구분선도 그대로 둔다" in prompt
