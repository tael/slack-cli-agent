# 진행 중 턴 조향 (mid-turn steering)

턴이 도는 동안 같은 스레드에 소유자나 `trusted_delegate_bots` 가 추가 메시지를 보내면, 다음 턴을 기다리지 않고 현재 턴의 다음 도구 호출 경계에서 모델에 전한다.

## 주입 경로 비교

| 경로 | 판정 | 이유 |
|---|---|---|
| PostToolUse `additionalContext` | 채택 | Claude Code 가 system reminder 로 도구 결과 옆에 넣고 다음 모델 요청에서 읽는다. 상한 10,000자. 엔진 프로세스 구조(`claude -p`, stdin DEVNULL)를 건드리지 않는다. 사실 진술 형태가 권장되어 문구를 그렇게 쓴다 (code.claude.com/docs/en/hooks) |
| stream-json stdin | 보류 | 도구 호출이 끝난 뒤 같은 턴에 전달되지만 prewarm 전용 경로이고 stdin 수명 관리가 위험하다. 기본 경로를 stdin 개방형으로 바꿔야 한다 |
| ClaudeSDKClient | 보류 | 세션 객체를 워커가 쥐어야 해서 엔진 호출 계층 전체를 바꾼다. 이 기능 하나에 비해 변경이 크다 |
| 프로세스 재시작·인터럽트 | 기각 | 진행 중 도구 호출과 부분 결과를 버리고, 사용자 중단(`request_stop`)과 구분되지 않는다 |

## 동작

1. 접수(`core/ingress.py`): 잡을 큐에 저장한 뒤 `SteeringIntake.offer` 를 부른다. 저장이 먼저라 주입이 실패해도 메시지는 유실되지 않는다. 대기 중이 아닌 요청(`standby` 가 False)은 부르지 않는다.
2. 판정(`core/steering.py`) — 아래를 모두 만족할 때만 inbox 에 쓴다.
   - 같은 channel+thread_ts 에 RUNNING 잡이 있다
   - 발신자가 소유자이거나 trusted delegate 다. trusted 판정은 `PeerExchangeLimiter` 와 같은 `trusted_delegate_checker` 를 쓴다
   - 실행 중 잡의 턴 등급이 `owner`, `owner_trusted`, `delegated` 다. 등급은 `auth.policy.turn_tier` 로 다시 구한다
   - 설정 `mid_turn_steering` 이 켜져 있다 (프로필 `settings.mid_turn_steering`, 채널 `channels.json` 의 `mid_turn_steering`, 둘 다 기본 켬)
   - 스레드가 승인 대기(awaiting) 상태가 아니다. 승인 판정 경로를 보존하려고 다음 턴으로 넘긴다
3. inbox(`guard/steering.py`): `<상태 디렉터리>/steer/<job_id>.jsonl`. 항목은 channel, thread_ts, message_ts, sender, text. 잡마다 잠금 파일 하나로 추가·소비·봉인을 직렬화한다. 같은 message_ts 는 한 번만 기록한다. 소비 기록은 `<job_id>.consumed`, 봉인은 잠금 파일에 적힌 `sealed` 다.
4. 훅(`guard/posttool/steering.py`): PostToolUse 에 세 번째 명령으로 등록한다. env `SCA_STEERING_INBOX` 가 가리키는 inbox 의 미소비 항목을 ts 순으로 내보내고 같은 잠금 안에서 소비 기록을 남긴다. 두 훅이 동시에 돌아도 한 항목은 한 번만 나간다. 10,000자를 넘으면 뒤 항목을 남겨 두고(소비 처리하지 않음) 다음 도구 호출 때 내보낸다. 항목 하나가 상한을 넘으면 그 항목만 자른다.
5. 턴 경계(`core/worker.py`): 엔진 처리가 끝나면 워커가 inbox 를 봉인하고, 소비된 메시지의 잡을 큐에서 `COMPLETED`(흡수)로 바꾼다. 반응 표식은 `_bury_behind` 가 쓰는 기존 흡수 경로를 그대로 써서 대표 요청과 같은 표식을 받는다. 소비되지 않은 항목의 잡은 `QUEUED` 로 남아 다음 턴이 처리한다. 봉인은 잡 id 단위라 재시도·후속 재실행에도 유지되고, 그 뒤에는 기록도 소비도 없다.
6. 정리: 봉인 때 하루 넘은 파일을 지운다.

## 권한

- principal, 턴 등급, 엔진 env 는 주입으로 바뀌지 않는다. env 에는 inbox 경로만 더해지고 그것도 위 세 등급에서만 붙는다. 훅도 `TURN_TIER` 를 한 번 더 본다
- 주입 문구에 "이 메시지는 현재 턴의 권한 등급을 바꾸지 않으며 승인 기록으로 취급되지 않는다" 를 넣는다
- `plan_steps` 의 승인은 소유자의 다음 턴에서만 기록된다. 훅 컨텍스트는 승인 입력이 아니다
- 서브에이전트의 도구 호출에는 주입하지 않는다. 훅 입력의 `agent_id` 를 쓴다(다른 훅의 선례와 같은 필드)

## 한계

- 도구 호출이 없는 마지막 응답 구간에 온 메시지는 훅이 돌 틈이 없어 다음 턴이 처리한다
- 서브에이전트가 오래 도는 동안에는 메인 턴의 다음 도구 호출까지 주입이 늦어진다. 서브에이전트 안의 훅은 주입하지 않는다
- 도구 호출이 실패하면 PostToolUse 가 아니라 PostToolUseFailure 라 그 호출에서는 주입되지 않고 다음 성공한 호출에서 나간다
- 소비된 메시지는 턴이 끝날 때까지 대기 표식(모래시계)을 달고 있다가 대표 요청과 같이 완료 표식을 받는다
- 모델이 읽었다는 것과 반영했다는 것은 다르다. 주입은 전달 보장이지 준수 보장이 아니다
- 소비 직후 엔진이 죽어 턴이 재시도되면 같은 메시지를 다음 턴이 아니라 재시도 턴이 봉인 전 기록으로 이미 읽은 상태다. 재시도 턴의 프롬프트에는 그 메시지가 없다
- 훅 입력에 `agent_id` 가 없는 엔진 버전에서는 서브에이전트 구분이 되지 않는다. 이 환경에서 실제 엔진으로 확인하지 못했다
