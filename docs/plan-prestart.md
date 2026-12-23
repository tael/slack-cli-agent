# 계획 미리 시작 (plan_prestart)

프로필 `settings` 에 `"plan_prestart": true` 를 넣으면 켠다. 기본은 꺼짐이고, 꺼져 있으면 훅 출력과 동작이 이전과 같다.

`settings.plan_effort` 에 `low` 같은 effort 단계를 넣으면 planner 호출(미리 시작과 직렬 모두)에 `--effort` 로 넘긴다. 비어 있거나 모르는 값이면 넘기지 않는다.

## 동작

- 켜는 조건: 옵션 on, 위임 가능한 턴, 계획 흐름 on, 응답 엔진이 claude
- 봇이 엔진 호출과 나란히 `claude -p --model haiku` 로 계획을 만들고, 원본 계획을 턴 단위 파일에 쓴다. 경로는 환경 변수 `SCA_PLAN_PRESTART` 로 훅에 간다
- 프롬프트 제출 때 계획이 끝나 있으면 보정해서 바로 컨텍스트로 준다
- 아직 진행 중이면 메인이 `Agent(subagent_type="planner", prompt="plan")` 을 부르고, 게이트가 결과를 기다렸다가 `[계획 도착]` 거부 사유로 계획을 준다
- 실패하거나 시간 초과(40초)면 이전의 직렬 planner 호출로 떨어진다. 이때 `plan` 한 단어 prompt 는 저장된 요청으로 바뀐다

## 감사 필드

- `plan_ready_sec`: 요청 시작부터 계획이 메인에 전달될 때까지. 직렬 경로에도 채운다
- `plan_wait_sec`, `plan_delivery`(prompt, gate, serial), `plan_prestart_status`, `plan_prestart_sec`

## 재사용 부품

- `core/oneshot_claude.py` 의 `OneShotClaude`: 도구 없는 일회성 `claude -p` 실행, 시간 제한, 프로세스 그룹 정리
