# sca-vijx 병렬 호출 지침 중복 정리

기준 위치(정본): `src/slack_cli_agent/assets/prompts/parallel_tool_calls_note.md`
(`ParallelToolCallsSection`, 비채팅·비어사이드 턴에 주입). 다른 문구는 정본을 반복하지 않는다.

## 지운 중복 (2건)

| # | 파일 | 겹친 문구 | 남긴 위치 |
|---|------|-----------|-----------|
| 1 | `assets/prompts/work_style_note.md` | "서로 독립인 도구 호출은 한 응답에 함께 부른다" | `parallel_tool_calls_note.md` |
| 2 | `prompt/sections.py` `ParallelToolCallsSection` docstring | "작업 방식 노트가 같은 말을 한국어로 한다" 는 서술 | 같은 docstring (정본이라고 고침) |

## 남긴 것 (겹쳐 보이나 역할이 다름)

| 파일 | 문구 | 남긴 이유 |
|------|------|-----------|
| `engine/guard_hooks.py` 가 배선한 `guard/posttool/parallel_nudge.py` `MESSAGE` | 독립 항목은 한 응답에 | 연속 단건 조회 직후 재환기용. 정본을 기억하지 못하는 시점에 반복 (모듈 docstring 근거) |
| `guard/pretool/serial_read_guard.py` `REASON_HEAD` | 독립 갈래는 한 응답에 함께 | 거부 사유. 대안 행동 지시를 겸함 |
| `guard/pretool/main_direct_guard.py`, `delegation_guard.py` | 의존 없는 일은 한 응답에 Agent 호출 | Agent 묶음 호출 지시. 일반 도구 묶음과 대상이 다름 |
| `assets/prompts/flow_note.md` 3단계, `prompt/flow_sections.py` `FLOW_MAIN_ONLY_LINES` | 의존 없는 갈래는 함께 시작 | 갈래 단위 규칙. `test_agent_delegation_gate.py` 가 "도구 호출을 묶어 부른다" 를 고정 |
| `assets/prompts/flow_delegation_note.md` 묶음 호출 항목, `debug_trace_note.md` | 지시문에 "한 응답에 묶어 호출" 을 적는다 | `assets/agents/lookup.md` 에 같은 줄이 없어 위임 지시문이 유일한 경로 |
| `assets/agents/*.md` (lookup 제외 10개) | 앞 결과 없이 부를 수 있는 조회는 한 응답에 | 작업자 컨텍스트는 메인 프롬프트를 받지 않는다 |

## 운영 덮어쓰기 제거 필요

- `~/.shinji/prompts/parallel_tool_calls_note.md` (104바이트, 한국어 한 줄): 저장소 영문 원본을 가린다. 제거하면 저장소 원본이 쓰인다. 이 작업에서는 수정하지 않았다.
- `~/.shinji/prompts/work_style_note.md`: 이미 해당 문구가 없다. 조치 없음. 다만 저장소 원본과 크게 달라 별도 점검 대상이다.

## parallel_nudge 미발화 진단

- 배선은 정상이다. `engine/guard_hooks.py` `_GUARD_HOOK_SETTINGS["hooks"]["PostToolUse"]` 가 `parallel_nudge.HOOK_SCRIPT` 를 등록하고, `engine/claude.py` `_settings_value` 가 `merge_settings(..., guard_hook_settings(), plan_agent_hook_settings(...))` 로 매 턴 합친다.
- `~/.shinji/parallel-nudge.jsonl` 은 12-14 21:45:30 이후 12-15, 12-16 에 0건이고 12-17 01:20 부터 다시 기록된다. 12-20 에는 540건이다. 영구 미발화가 아니라 이틀 공백이다.
- 공백 구간 `~/.shinji/pretool-guards.jsonl` 은 12-15·16 에 `main_direct_guard` deny 와 `plan_agent_gate` 기록만 있다. 위임 턴의 메인은 직접 조회가 PreToolUse 에서 거부되고 PostToolUse 는 거부된 호출에 발화하지 않는다. 남는 응답은 Agent 호출이라 `parallel_nudge.is_read` 가 거짓이고 `single_read_run` 이 0 이다.
- 훅 코드(`parallel_nudge.py`, `guard_hooks.py`)는 12-14~17 사이 변경이 없다. 코드 결함은 찾지 못해 고치지 않았다.
