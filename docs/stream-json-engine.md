# claude 엔진 stream-json 출력 (stream_json)

- 프로필 `primary_engine.options.stream_json` 이 JSON `true` 이면 `claude -p` 를 `--output-format stream-json --verbose` 로 돌리고, result 이벤트가 오면 프로세스 종료를 기다리지 않고 응답을 돌려준다
    - 기본은 꺼짐. 문자열 `"true"` 등은 꺼짐으로 읽는다
    - 오너 DM 대화형 턴(`dm_session`)은 영향 없이 json 그대로
- 조기 반환 조건(`ClaudeEngine.result_is_final`)
    - 그 result 를 종료코드 0 으로 파싱해 성공이고 침묵 본문이 아님
    - 마지막 `background_tasks_changed` 의 tasks 가 비어 있음(미완료 백그라운드 태스크가 있으면 둘째 result 까지 기다림)
    - 아니면 지금처럼 프로세스 종료까지 기다린다(is_error, 한도, 빈 응답, 비0 종료)
- 회수(`engine/stream_json.py`)
    - 요청 기한 타이머를 그대로 두고, 만료 시 그룹 SIGTERM, 5초 뒤 SIGKILL(조기 반환 뒤에는 예외 없이)
    - 자연 종료는 신호 없이 `wait()` 로 회수하고 리더 스레드를 정리
    - 워커 종료 시 `terminate_live_stream_json()` 이 남은 그룹을 종료
- 확인: audit request 행의 `time_breakdown.other_sec` 이 줄어든다(sim 에서 약 2.0초 -> 0.02초)
- 끄기: 프로필에서 옵션을 지우고 재기동

## 미리 띄우기 (prewarm)

- 프로필 `primary_engine.options.prewarm` 이 JSON `true` 이고 `stream_json` 도 `true` 일 때만 동작한다(기본 꺼짐)
- 핸들러가 세션·도구·시스템 프롬프트를 정한 직후 claude 를 `--input-format stream-json` 으로 띄우고, 슬랙 조회·검색 발췌로 사용자 프롬프트를 만드는 동안 기동(MCP 연결 포함)을 병행한다. 프롬프트가 완성되면 stdin 으로 user 메시지를 보낸다
- 엔진 호출 시점에 지금 만들었을 명령줄(프롬프트 제외)·환경(기한·지식 파일 제외)·지식 텍스트가 미리 띄운 것과 같을 때만 쓴다. 다르면 종료하고 기존 방식으로 새로 띄운다(로그 `미리 띄운 엔진이 이번 호출과 달라`)
- 새 세션 재시도, 보조 엔진, 모델 후보 재시도, 후속 재실행은 미리 띄운 프로세스를 쓰지 않는다(요청당 한 번만 소비)
- 흡수·예외·엔진 호출 전 종료에서는 `_handle` 의 finally 가 프로세스를 종료한다. 워커 종료 시 남은 것도 `terminate_live_stream_json()` 이 종료한다
- 요청 기한은 프로세스 시작부터 센다
- 확인: 로그 `미리 띄운 엔진에 프롬프트를 전달한다 : ... 기동 후 N초`(N 이 pre_engine 과 겹친 시간), audit `time_breakdown.startup_sec` 이 줄어든다

## SDK 실행 (sdk)

- type `claude` 엔진은 턴을 `claude-agent-sdk` 의 `ClaudeSDKClient` 로 실행한다(기본값). 프로필의 엔진 `options.sdk` 가 JSON `false` 일 때만 `claude -p` 로 실행한다
- 새 엔진 type 이 아니라 옵션인 이유: claude 이름이 설정 파일·환경 정책·트랜스크립트 리더·파이프라인 여러 곳에 묶여 있다
- 명령줄: 엔진이 만든 인자에서 `-p` 와 끝의 프롬프트를 빼고 `--input-format stream-json` 을 붙인다(`sdk_argv`). 나머지 인자는 `stream_json` 과 같다
- 순서(`engine/claude_sdk_bridge.py` 의 `SdkRun`): 프로세스 시작 -> `connect()` 의 initialize 교환 -> `query()` 로 프롬프트 전달 -> 출력 끝까지 읽기 -> `disconnect()`. 세션은 전용 스레드의 이벤트 루프에서 돈다
- SDK 기본 transport 를 쓰지 않는 이유: `os.environ` 을 상속하고 프로세스 그룹을 나누지 않는다. `StreamJsonRun` 위의 transport 를 써서 환경(엔진 환경에 `CLAUDE_CODE_ENTRYPOINT=sdk-py` 만 추가)·기한·취소·그룹 종료가 다른 엔진 턴과 같다
- 응답은 원본 이벤트 줄을 `ClaudeEngine.parse` 가 읽어 만든다. 연결 교환 줄(`control_*`)은 계정 정보가 들어 있고 턴의 출력이 아니라서 뺀다
- 우선순위: 대화형(`dm_session`) > sdk > stream_json
- `prewarm` 도 켜져 있으면 사전기동 프로세스가 SDK 세션이다. 프롬프트를 만드는 동안 연결까지 마치고 `query()` 만 남긴다. 사전기동을 못 쓴 턴은 같은 `SdkRun` 을 새로 만든다
- 연결 제한 시간: SDK 기본값 60초를 쓰지 않고 프로세스 기한까지 기다린다. 장비 부하가 높으면 기동이 60초를 넘기도 하고, 종료 후 재시도하면 부하만 늘어난다. 브리지가 워커 환경의 `CLAUDE_CODE_STREAM_CLOSE_TIMEOUT` 을 24시간으로 둔다(이미 값이 있으면 그 값)
- 연결에 실패하면: 사전기동은 `write_failed` 로 새로 띄우고, 새로 띄운 턴은 프로세스의 종료코드와 stderr 를 그대로 돌려준다
- 보조 호출(빠른 응답, 인사 답변, 재계획, 완료 검사, 표현 교정, 패치노트)은 항상 SDK 세션으로 실행한다. 1차 엔진이 codex 등 다른 엔진이어도 같고, `options.sdk` 의 영향을 받지 않는다. 시작 지점은 `guard/claude_call.py`
- 보조 호출의 `--output-format` 은 받을 형식(text, json, stream-json)을 정한다. `engine/claude_sdk_call.py` 의 `SdkProcess` 가 SDK 인자로 바꿔 실행하고 출력을 그 형식으로 돌려준다
- 설치: 필수 의존성이라 패키지 설치에 포함된다. import 에 실패하면 기동 전 점검이 기동을 막는다. 기동 뒤 실패하면 턴은 경고 로그 `claude-agent-sdk 를 불러오지 못해` 를 남기고 stream_json 경로로 실행하고, 보조 호출은 실행 파일이 없을 때와 같은 오류로 처리한다
- 확인: 세션 transcript 의 `entrypoint` 가 `sdk-py`(`claude -p` 는 `sdk-cli`), audit request 행의 `warm_hit`
- 되돌리기: 프로필 엔진 `options` 에 `"sdk": false` 를 넣고 재기동
