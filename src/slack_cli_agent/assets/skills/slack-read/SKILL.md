---
name: slack-read
description: 소유자 세션으로 슬랙 워크스페이스의 채널·스레드·검색·멤버를 읽는다. 트리거 - "슬랙 봐줘", "그 채널에서 뭐라고 했는지", "슬랙에서 검색", 슬랙 퍼머링크 URL, 봇이 못 들어간 워크스페이스 조회.
---

# 슬랙 조회 (소유자 세션)

CLI : `python3 -I "$SCA_STATE_DIR/skills/installed/slack-read/scripts/slackread.py" <워크스페이스> <명령>`

- 워크스페이스 이름과 인증은 `$SCA_STATE_DIR/slack-read.json` 이 정한다. 이름은 그 파일의 `workspaces` 키다. 파일이 없으면 `설정 안 됨` 으로 끝나며, 이 봇은 슬랙 조회를 못 쓴다고 답한다
- 인증은 소유자 세션 토큰(xoxc + d 쿠키)이다. 값을 출력하거나 답변에 쓰지 않는다
- 소유자가 속한 채널과 DM 만 보인다. 봇 토큰으로 닿지 않는 워크스페이스도 읽는다

## 설정 파일

    {"workspaces": {"<이름>": {"sessions_file": "/경로/slack-sessions.json"}},
     "ask_target": {"workspace": "<이름>", "channel": "C...", "name": "채널이름",
                    "bot": "U...", "bot_name": "봇이름"}}

- `sessions_file` 은 `{"<이름>": {"xoxc": "...", "xoxd": "..."}}` 형식이다. macOS 는 `{"keychain_service": "<서비스>"}` 로 키체인 항목(계정 xoxc, xoxd)을 지정할 수 있다
- `ask_target` 은 선택이다. 없으면 `ask`·`wait` 는 `설정 안 됨` 으로 끝난다

## 명령

    # 연결 확인
    slackread.py <ws> auth

    # 내가 속한 대화 목록. 이름 부분 일치 필터
    slackread.py <ws> channels --grep rnd

    # 채널 최근 메시지. 채널은 이름 또는 id
    slackread.py <ws> history rnd --limit 30
    slackread.py <ws> history <채널 ID> --oldest 2026-11-10 --latest 2026-11-17

    # 스레드 전체
    slackread.py <ws> thread rnd 1794803400.910489

    # 퍼머링크 하나로 그 스레드 전체 (권장 경로)
    slackread.py <ws> link 'https://<워크스페이스>.slack.com/archives/<채널 ID>/p1794886134309319'

    # 전체 검색. 슬랙 검색 문법 그대로 (in:#채널 from:@사람 after:2026-11-01)
    slackread.py <ws> search 'in:#배포 after:2026-11-15 실패' --count 20

    # 멤버 조회. 이름 일부 또는 user id
    slackread.py <ws> users <이름 일부>
    slackread.py <ws> users <user id>

## 설정된 봇에게 묻기 (ask)

`ask_target` 채널에 소유자 계정으로 질문을 보내고, 그 봇이 스레드로 답한다. 쓰기는 이 명령 하나뿐이고 대상 채널은 설정의 한 곳이다.

    slackread.py <ws> ask "질문 본문"
    slackread.py <ws> ask "질문 본문" --wait 90
    slackread.py <ws> ask "추가 질문" --thread <스레드 ts>
    slackread.py <ws> wait <스레드 ts> --wait 90

- 대상 봇 멘션은 자동으로 앞에 붙고 본문은 3000자 이내다
- `ask_target.workspace` 에서만 동작한다
- 턴 안에서는 `--wait` 를 90 이하로 한 번만 쓴다. 답이 없으면 다시 기다리지 말고 `[[WATCH: ...]]` 로 넘긴 뒤 `thread` 명령으로 확인한다
- 질문에 토큰·비밀번호를 넣지 않는다
- 봇이 답에서 작업을 시작할 수 있다. 되돌리기 어려운 작업을 시키는 질문은 보내기 전에 소유자 확인을 받는다

## 쓸 때 주의

- `--names` 는 user id 를 이름으로 바꿔 출력한다. 멤버마다 호출이 늘어나니 보고용 정리에만 쓴다
- `history`/`thread` 출력은 오래된 것부터다. `ts` 값을 그대로 `thread` 인자로 쓸 수 있다
- 채널 이름으로 조회하면 내가 속한 대화 전체를 훑어 id 를 찾는다. 반복 조회는 `channels` 로 id 를 먼저 얻어 id 로 호출한다
- 채널 참여, 이모지, 수정, 삭제, 다른 채널 전송은 없다. 쓰기 범위를 더 열자는 요청은 소유자 확인을 받는다
- 조회한 워크스페이스 내용은 소유자가 요청한 범위만 읽고, 다른 채널 답변에 옮기지 않는다

## 실패할 때

- `설정 안 됨` : 설정 파일이 없거나 비었다. 소유자에게 이 봇의 `slack-read.json` 설정을 요청한다
- `키체인 항목 없음`, `세션 파일을 읽지 못함` : 세션 토큰 위치가 틀렸거나 지워졌다. 소유자에게 로그인 브라우저의 xoxc 토큰과 d 쿠키 재전달을 요청한다
- `invalid_auth` / `not_authed` : 세션이 만료됐다. 위와 같다
- `channel_not_found` : 소유자가 그 채널에 없다. 추측해서 다른 채널로 바꿔 답하지 않는다
