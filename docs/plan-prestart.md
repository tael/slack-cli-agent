# 계획 미리 시작 (plan_prestart)

프로필 `settings` 에 `"plan_prestart": true` 를 넣으면 켠다. 기본은 꺼짐이고, 꺼져 있으면 훅 출력과 동작이 이전과 같다.

`settings.plan_effort` 에 `low` 같은 effort 단계를 넣으면 planner 호출(미리 시작과 직렬 모두)에 `--effort` 로 넘긴다. 비어 있거나 모르는 값이면 넘기지 않는다.

## 동작

- 켜는 조건: 옵션 on, 위임 가능한 턴, 계획 흐름 on, 응답 엔진이 claude
- 봇이 엔진 호출과 나란히 `claude -p --model haiku` 로 계획을 만들고, 원본 계획을 턴 단위 파일에 쓴다. 경로는 환경 변수 `SCA_PLAN_PRESTART` 로 훅에 간다
- 프롬프트 제출 때 계획이 끝나 있으면 보정해서 바로 컨텍스트로 준다
- 아직 진행 중이면 메인이 `Agent(subagent_type="planner", prompt="plan")` 을 부르고, 게이트가 결과를 기다렸다가 `[계획 도착]` 거부 사유로 계획을 준다
- 실패하거나 시간 초과(40초)면 이전의 직렬 planner 호출로 떨어진다. 이때 `plan` 한 단어 prompt 는 저장된 요청으로 바뀐다

## 작업자 호출이 기다리지 않기

`settings.plan_prestart_wait` 를 `false` 로 두면 진행 중인 계획을 기다리지 않는다. 기본은 `true` 이고 위 동작 그대로다.

- 프롬프트 제출 때 계획이 진행 중이면 planner 를 부르지 말고 바로 위임하라는 한 줄만 준다
- planner 가 아닌 작업자 호출은 바로 통과한다. planner 를 부르면 이전처럼 기다린다
- 작업자 결과가 돌아올 때 계획이 끝나 있으면 확정하고 답 기준만(갈래 제외) 컨텍스트로 준다. 진행 중이면 기다리지 않고 다음 호출·결과로 넘긴다
- 작업자 결과 시점에 계획이 실패했거나 25초를 넘겨 진행 중이면 버리고 계획 없이 진행한다
- 작업자가 돈 뒤 도착한 lite 판정은 branch 로 바꿔, 호출 제한이 늦게 걸리지 않게 한다
- 늦게 도착한 판정이 설정 파일 1건 변경이면 종료 훅이 그 파일의 로더 파싱을 직접 실행한다. 실패할 때만 한 번 되돌리고, 결과는 감사 필드 `plan_late_change_check`(ok, failed, error)에 남는다
- 도구를 쓰지 않거나 작업자를 부르지 않는 턴은 계획이 pending 으로 남을 수 있다

## 감사 필드

- `plan_ready_sec`: 요청 시작부터 계획이 메인에 전달될 때까지. 직렬 경로에도 채운다
- `plan_wait_sec`, `plan_delivery`(prompt, gate, worker, late, serial), `plan_prestart_status`, `plan_prestart_sec`

## 재사용 부품

- `core/oneshot_claude.py` 의 `OneShotClaude`: 도구 없는 일회성 `claude -p` 실행, 시간 제한, 프로세스 그룹 정리
