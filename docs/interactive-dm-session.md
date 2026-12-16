# 오너 DM 대화형 세션 (dm_session)

## 무엇을 하는가
- 프로필 `primary_engine.options.dm_session` 이 `"interactive"` 이면, 오너 DM 턴을 `claude -p` 대신 대화형 claude 로 돌린다
    - 선택은 `Engine.transport_for(request)` (engine/transport.py, engine/runner.py) 에서 한다
    - 켜짐 판정은 `ClaudeEngine.wants_interactive`, 옵션 해석은 engine/dm_session.py
- 켜짐 조건은 문자열 `"interactive"` 하나뿐이다. 옵션이 없으면 조용히 꺼짐, 다른 값이면 꺼지고 프로필·값 조합마다 한 번 로그를 남긴다
- 오너 DM 이 아닌 턴(채널, 타인 DM, 위임 턴, 추가 호출)은 항상 `-p` 로 돈다
- 대화형 경로 결과는 `-p` 모양의 result JSON 이고, 최상위에 `interactive` 객체가 더해진다

## 봇 하나에 켜기
- 프로필 JSON 의 `primary_engine.options` 에 한 줄을 더한다

```json
"primary_engine": {
  "type": "claude",
  "options": { "dm_session": "interactive" }
}
```

- 다른 옵션(`accounts` 등)은 그대로 둔다
- 봇 재기동 뒤 다음 오너 DM 턴부터 적용된다

## 관찰된 사실
- 대화형 경로는 `CI=1` 을 넘기지 않는다. `CI=1` 이 teams 기능을 막기 때문이다
- `--add-dir` 마다 확인 대화상자가 뜨고, 하나당 약 3초가 걸린다
- 팀원(teammate)은 턴이 끝나면 함께 끝난다
- 권한 프롬프트는 Esc 로 거부한다. 거부 건수는 감사 행에 남는다
- 같은 세션 id 로 `-p` 와 대화형을 오가며 이어짐을 확인했다

## 감사 행 필드
- 요청 행(`record_request`)에 아래 키가 더해진다
    - `execution_path`: `interactive`, `interactive_fallback`, `print` 중 하나
    - `interactive_teammates`: 결과의 `interactive.teammate_count`, 있을 때만
    - `interactive_permission_denials`: 거부한 권한 프롬프트 수, 있을 때만
- 키가 붙는 턴은 두 가지다
    - 요청이 `interactive_session=True` 인 오너 DM 턴. 결과에 `interactive` 블록이 없으면 `print`
    - 결과에 `interactive` 블록이 있는 턴
- 그 밖의 턴 행은 이전과 바이트 단위로 같다
- `interactive_fallback` 은 대화형을 시도했다가 `-p` 로 내려앉은 턴이다

## 되돌리기
- 프로필에서 `dm_session` 옵션을 지우고 봇을 재기동한다
- 다음 턴은 같은 세션 id 로 `-p` 가 이어받는다. 대화 맥락은 끊기지 않는다
- 코드 되돌림은 필요 없다

## 확인 방법
- 감사 로그에서 최근 오너 DM 행의 `execution_path` 를 본다
    - `interactive` 가 나오면 켜진 것이다
    - `interactive_fallback` 이 잦으면 대화형 시작이나 완료 판정이 실패하는 것이니 로그를 먼저 본다
    - `print` 만 나오면 옵션이 안 먹은 것이다. 프로필 경로와 재기동 여부를 확인한다
- 감사 필드 시험: `tests/unit/test_audit_execution_path.py`
