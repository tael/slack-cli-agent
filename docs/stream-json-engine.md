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
- 계획 선기동(plan_prestart) 턴은 결과 파일 경로를 미리 정해 미리 띄운 프로세스 환경에 싣는다
- 확인: 로그 `미리 띄운 엔진에 프롬프트를 전달한다 : ... 기동 후 N초`(N 이 pre_engine 과 겹친 시간), audit `time_breakdown.startup_sec` 이 줄어든다

## SDK 경유 (sdk)

- 프로필 `primary_engine.options.sdk` 가 JSON `true` 인 type `claude` 프로필은 턴을 `claude-agent-sdk` 로 읽는다(기본 꺼짐, 문자열 `"true"` 는 꺼짐)
- 새 엔진 type 이 아니라 옵션인 이유: claude 이름이 설정 파일·환경 정책·트랜스크립트 리더·파이프라인 여러 곳에 묶여 있다
- 명령줄은 `stream_json` 과 같고(`--output-format stream-json --verbose`), 환경은 엔진 환경 그대로에 `CLAUDE_CODE_ENTRYPOINT=sdk-py` 만 더한다. `os.environ` 을 잇지 않고 SDK 번들 CLI 도 쓰지 않는다
- 턴마다 프로세스 하나: `asyncio.run` 안에서 SDK 클라이언트가 연결해 result 까지 읽고 끊는다. 원시 이벤트 줄이 그대로 stdout 으로 돌아가 `ClaudeEngine.parse` 는 달라지지 않는다
- 기한·취소·프로세스 그룹 종료는 `StreamJsonRun` 이 맡는다(다른 엔진 턴과 같음)
- 우선순위: 대화형(`dm_session`) > sdk > stream_json.
- 프로필 옵션 `sdk`가 켜진 턴도 `prewarm` 옵션이 켜져 있으면 prewarm 프로세스를 사용함. SDK를 거치지 않고 `stream-json` 입력으로 직접 실행하므로 `claude-agent-sdk`를 로드하지 않으며, `prewarm` 옵션이 꺼져 있으면 미스 사유는 `prewarm_off`임.
- prewarm 프로세스 환경에는 `CLAUDE_CODE_ENTRYPOINT=sdk-py`가 없음. 이 변수를 포함한 실행과 제외한 실행을 같은 명령으로 각 1회 비교한 결과 `init` 이벤트와 `rate_limit_event` 내용이 동일했고, 차이는 `init`의 `startup_timing.entrypoint` 자기 보고 값(`sdk-py`·`sdk-cli`)과 세션·시각 등 매 실행 값뿐이었음. 이에 따라 prewarm 턴에는 해당 변수를 넣지 않으며, 불일치·재시도로 prewarm 프로세스를 사용하지 못하고 SDK 경로로 실행할 때만 적용됨.
- 설치: `uv sync --extra sdk`. 패키지가 없거나 불러오지 못하면 경고 로그 `claude-agent-sdk 를 불러오지 못해` 를 남기고 stream_json 과 같은 경로로 턴을 돌린다
- 확인: 해당 턴 raw 의 init 이벤트 `apiKeySource`
