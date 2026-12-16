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

## 롤백
- 원리: 세션 지문에 실행 방식(`-p`·대화형)이 들어 있다. 옵션을 켜거나 지운 뒤 첫 오너 DM 턴은 지문이 달라 새 세션을 열고, 앞 대화는 기존 지침 변경 때와 같은 방식으로 다시 넣는다. 그 뒤 턴은 새 세션을 이어간다
- 이유: claude 세션은 처음 연 턴의 도구 스키마를 유지한다. `-p` 로 연 세션을 대화형 턴이 이어 쓰면 Agent 도구에 팀원 `name` 인자가 없어 팀원이 생기지 않았다(운영 실측)
- 옵션 롤백 (코드 되돌림 불필요)
    - 1. 프로필 JSON 의 `primary_engine.options` 에서 `"dm_session": "interactive"` 한 줄을 지운다. 다른 옵션(`accounts` 등)은 둔다
    - 2. 켤 때 만든 백업 파일이 있으면 그 파일로 프로필을 되돌려도 같다. 백업 뒤에 바꾼 다른 설정이 있는지 diff 로 먼저 본다
    - 3. 워커를 재기동한다
        - 직접: `launchctl kickstart -k gui/$UID/local.<bot>.worker`
        - 감독 경유: 재기동 마커(`apply-request`)를 써서 supervisor 가 적용하게 한다
    - 4. 진행 중인 턴이 있으면 끝날 때까지 기다린 뒤 재기동한다. 도중에 끊으면 그 턴이 실패한다
- 확인 방법 (감사 로그 `audit.jsonl`)
    - 재기동 뒤 첫 오너 DM 턴부터 요청 행에 `execution_path` 키가 없어야 한다
    - 키가 없다는 것은 옵션이 꺼져 있어 요청 행이 대화형 도입 전과 같은 모양이라는 뜻이다
    - 켜 둔 동안 쌓인 `interactive`, `interactive_fallback` 행은 그대로 남는다. 시각으로 구분한다
    - 롤백 뒤 첫 턴 행은 `context_reset` 이 true 이고 세션 id 가 새 값이다. 그다음 턴부터 그 id 를 이어간다
- 코드 롤백 (대화형 코드 자체가 문제일 때만)
    - `scripts/deploy.sh --to <sha>` 로 대화형 도입 전 커밋(PR #391 이전)에 운영 체크아웃을 옮긴다
    - 이 스크립트가 하는 일
        - 대상 커밋이 개발·운영 두 체크아웃 중 하나에 있는지 확인한다
        - `--to` 일 때는 트렁크 확인과 필수 체크 확인을 건너뛴다. 이미 운영에 올랐던 커밋이기 때문이다
        - 운영 체크아웃에만 있는 커밋이 원격 브랜치나 태그에 없으면 거부한다
        - 운영 체크아웃을 `main` 으로 옮기고 가상환경을 맞춘다
        - 이 체크아웃을 설치본으로 쓰는 모든 봇에 배포 대상을 기록하고, 감독을 재기동하고, 재기동 마커를 쓴다
        - 워커와 ingress 의 PID 가 바뀌고 기동 커밋이 대상과 같을 때까지 확인한다(최대 900초)
    - 턴 안에서 돌릴 때는 `nohup` 으로 떼어서 돌린다. 재기동이 그 턴을 함께 끊기 때문이다
    - 코드를 되돌려도 프로필에 남은 `dm_session` 옵션은 옛 코드가 읽지 않아 무시된다. 그래도 옵션은 같이 지운다
- 롤백 시험: `tests/unit/test_claude_interactive_compat.py` 의 `TestRollbackByRemovingOption`
    - 엔진 단위: 같은 세션 기록으로 옵션이 켜져 있으면 대화형 전송, 지우면 `transport_for` 가 `None` 이고 `-p` 인자열이 옵션 없는 봇과 같음을 확인한다
    - 파이프라인 단위: `tests/unit/test_session_mode_fingerprint.py` 가 실행 방식이 바뀐 첫 턴의 새 세션을 확인한다
    - 옵션을 지운 프로필의 인자열이 옵션이 처음부터 없던 프로필과 바이트 단위로 같음을 확인한다

## 확인 방법
- 감사 로그에서 최근 오너 DM 행의 `execution_path` 를 본다
    - `interactive` 가 나오면 켜진 것이다
    - `interactive_fallback` 이 잦으면 대화형 시작이나 완료 판정이 실패하는 것이니 로그를 먼저 본다
    - `print` 만 나오면 옵션이 안 먹은 것이다. 프로필 경로와 재기동 여부를 확인한다
- 감사 필드 시험: `tests/unit/test_audit_execution_path.py`
