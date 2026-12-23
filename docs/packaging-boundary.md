# 패키징 경계 — 설치물과 운영물

사용자 지시(2026-09-15) — "설치 하면 바로 쓸 수 있는 패키징으로 방향성을
잡는다. 따라서, 소스코드 자체와 점점 변경되어 커스터마이즈 되는 영역이 나누어져
관리되어야 한다."

## 무엇을 어디에 두는가

| 구분 | 위치 | 성질 |
|---|---|---|
| 설치물 | `src/slack_cli_agent/` | pip 로 설치·갱신된다. 봇마다 다르지 않다 |
| 설치물(동봉 자료) | 패키지 안의 기본 프롬프트·예시 프로필 | 설치 직후 기동에 필요한 최소값 |
| 운영물(설정) | 프로필 JSON (`profiles/<이름>.json`) | 조직 고유값. 저장소에 안 올린다 |
| 운영물(상태) | 상태 디렉터리 `~/.<봇이름>/` | 프롬프트, 지식, 채널 목록, 기록, DB |
| 운영물(확장) | `Profile.plugins` 가 가리키는 모듈 | 그 조직 전용 명령·권한·프롬프트 조각 |
| 운영물(외부 SaaS 배포 정본) | `slack-apps/<이름>.json` | 슬랙에 실제로 올라간 앱 설정의 사본. 조직 고유값이라 저장소에 안 올린다 |
| 설치물(정책 원천) | `slack-apps/_template.json` | 새 봇이 받을 스코프·이벤트·앱 홈. 모든 봇의 최소 정책이다. 이벤트와 앱 홈은 봇마다 같고, 스코프는 더 받을 수 있다 |

상태 디렉터리 안의 구성은 `config/paths.py` 의 `StatePaths` 가 단일 출처다.

엔진 settings(`engine/settings-claude*.json`)도 운영물이다. 어느 파일이 어느
요청에 걸리고 본보기를 어떻게 까는지는 [docs/엔진-settings-운영.md](엔진-settings-운영.md) 에 있다.

## 지켜야 할 규칙

- **조직 고유값을 설치물에 두지 않는다.** 채널 ID·사람 이름·회사 문구는 프로필과
  상태 디렉터리에만 둔다. 이미 `RuntimeSettings` 의 기본값이 빈 집합인 것이 그
  이유다
- **운영물을 저장소에 올리지 않는다.** `.gitignore` 가 `profiles/*.json` 과
  `prompts/*.md`, `persona/` 를 막는다. 예시(`*.example.json`)만 올린다
- **설치물 갱신이 운영물을 덮지 않는다.** 기본 자료를 상태 디렉터리에 쓸 때는
  이미 있는 파일을 건드리지 않는다
- **설치물이 운영물의 부재로 기동에 실패하면 그것은 설계 결함이다.** 사람이
  손으로 파일을 만들어야 도는 상태는 "설치하면 바로" 가 아니다
- **외부 SaaS 에 있는 설정도 운영물이다.** 슬랙 앱 설정은 코드와 똑같이 봇의
  동작을 정하는데 이 저장소 밖에 산다. 그래서 봇 3개의 DM 이 꺼진 채로 돌았고
  단위 시험 2325건이 전부 통과했다(sca-1v7). 정본을 `slack-apps/` 에 두어
  작업 트리에서 볼 수 있게 하고, 실제 설정과 어긋났는지는
  `tools/slack-app.py diff` 가 본다. 계약은 `slack/manifest.py` 에 있고
  시험과 그 명령이 같은 것을 읽는다
- **그 대조를 읽는 계기도 운영물이다**(sca-4eo). 어느 봇의 app ID 가 어느
  정본에 대응하는지는 `~/.slack-app-config/registry.json` 에 둔다. 조직
  고유값이라 저장소에 안 넣는다. `tools/slack-app.py audit` 이 그 전체를
  돌고, `local.manifest-audit` 이 매일 10:00 에 그것을 불러 차이를 소유자
  DM 으로 알린다. app ID 를 잃은 봇은 `discover` 로 되찾는다

## 상태 디렉터리 안은 다시 둘로 갈린다

`state_dir` 하나에 성질이 다른 것이 같이 있다. 백업·이전·초기화 기준을 세우려면
이 둘을 갈라야 한다.

    사람이 편집한다    prompts/, agents/, persona/knowledge/, channels.json
    기계가 쌓는다      persona/learned/, state.db, audit.jsonl, responses/,
                      proposals/, state.json, engine/, engine_state.json

원본 bot.py 는 `bot.pid` 로 재시작 대상을 골랐지만 이 판에는 그 파일이 없다.
재시작은 launchd 가 맡는다 - 프로세스는 종료만 하고 launch_label 로 등록된
LaunchAgent 가 다시 띄운다 (sca-9q8).

봇을 다른 기기로 옮길 때 가져가야 하는 것은 앞쪽이고, 뒤쪽은 다시 만들어진다.
지금은 경로만 봐서 그 구분이 드러나지 않는다.

## 종료 검수가 읽는 조직 값 파일

종료 검수(guard/finish_review.py)의 판정 가운데 조직마다 다른 값은 패키지에 없고
상태 디렉터리 바로 아래 파일에서 읽는다. 엔진이 `SCA_STATE_DIR` 로 상태 디렉터리를
넘긴다. 한 줄에 하나, `#` 뒤는 주석이다. 파일이 없거나 비면 그 값 없이 판정한다.

    retired_names.txt     답에 쓰면 안 되는 폐기된 이름. 글자 그대로
    not_item_codes.txt    항목 위치가 아니라 이름인 코드(S3, Q1 ...). 코드 전체에 맞는 정규식
    code_markers.txt      코드를 봤다는 표시(체크아웃 경로, 조회 래퍼 이름). 정규식
    doc_words.txt         첫 문단이 이 말로 시작하면 문서 중심 답으로 본다. 정규식, 대소문자 무시
    rhetorical_stems.txt  "-ㄹ까요" 로 끝나도 진행을 묻는 말이 아닌 그 봇의 인사말 어간. 글자 그대로

정규식 줄이 잘못돼 있으면 그 줄만 건너뛴다. 한국어 문법상 반문인 어간(일, 럴, 있을 ...)은
조직 값이 아니라 패키지에 그대로 둔다.

## 2026-09-15 에 어긋나 있던 것 (2026-09-17 재확인, 이 목록은 해소)

아래는 그 조사에서 적은 항목과 지금 확인한 상태다. 실제 코드로 다시 본 것이지
닫힌 이슈 목록을 옮긴 것이 아니다. 이 목록의 여섯 항목은 2026-12-06 에 다시 봐도
해소돼 있다. 경계 전체가 맞는다는 뜻은 아니다. 그 뒤에 찾은 어긋남은 아래
"지금도 어긋나 있는 것" 에 있다.

- **설치 직후 기동하지 못한다** → `PromptLibrary` 가 상태 디렉터리에 파일이
  없으면 패키지 동봉본(`assets/prompts/`)을 읽는다
- **패키지에 동봉 자료가 없다** → `pyproject.toml` 의
  `[tool.setuptools.package-data]` 가 프롬프트와 웹 자산을 담는다
- **상태 디렉터리를 처음 세우는 명령이 없다** → `init` 명령이 프로필 뼈대와
  상태 디렉터리 구조를 만든다. 이미 있는 것은 덮지 않는다
- **프로필 검색 경로의 기본값이 현재 디렉터리다** → 환경변수, 사용자 설정
  디렉터리, 현재 디렉터리 순으로 본다(sca-jl4.3)
- **슬랙 토큰이 환경변수에만 있다** → `credentials.json` 을 쓸 수 있다. 환경
  변수는 그대로 남아 있고 둘 중 실제로 고른 쪽만 연다
- **`StatePaths.profile` 이 남아 있다** → 지웠다(sca-jl4.6)

## 봇 이름은 프로필에서 받는다 (2026-12-11)

설치물의 코드와 동봉 자료에는 봇 이름과 워크스페이스 이름을 두지 않는다.
`tests/unit/test_bot_names.py` 와 `tests/unit/test_default_agents.py` 가 지금 운영
중인 봇 이름이 `src/` 와 동봉 지시문에 다시 들어오면 실패한다.

- 프로필 `call_names`: 사람이 문장에서 이 봇을 부르는 이름. 그림자 라우터의 봇 관리
  규칙과 `!<이름>` 접두가 쓴다
- 프로필 `other_bot_names`: 이 봇이 일을 넘기거나 언급하는 다른 봇 이름. 그림자
  라우터의 무응답 규칙과 위임 주장 audit(`core/handoff_claim.py`)이 쓴다
- 둘 다 없으면 빈 목록이다. 그때는 이름 없이 "봇·에이전트" 낱말로만 걸린다
- 라우터 규칙은 `<<SELF>>`·`<<BOTS>>` 자리를 이름으로 채운다. `route_reason` 에는 자리
  표기가 남아 봇마다 같은 값으로 집계된다. 워크플로 id 는 `bot-maintenance`,
  라우터 판은 `rule-v4` 다
- 감시 완료 중복 판정 지시문은 답한 쪽을 이름 대신 "이 봇" 으로 부른다

## 동봉 플러그인 (2026-12-06)

조직 하나에만 맞는 안내를 core 섹션 목록에서 빼 패키지에 동봉한 플러그인으로 옮겼다.
프로필 `plugins` 에 적어야 켜진다.

    slack_cli_agent.plugin.peer      프로필 peer 로 짝 봇 되살리기 안내를 싣는다
    slack_cli_agent.plugin.airflow   채널 airflow_admins 의 턴에 Airflow 안내를 싣는다

- `airflow_ctl` 이나 `peer` 가 있는데 해당 플러그인이 없으면 기동 로그에 경고가 남는다.
  권한은 열리고 안내만 빠지는 상태라서다
- Airflow 안내 본문(`prompts/airflow_note.md`)은 패키지 기본본이 없다. 한 조직의 운영
  절차라서다. 플러그인을 켜고 이 파일이 없으면 기동 점검 `airflow_note` 가 경고한다.
  파일 없이 돌면 airflow 관리자의 턴은 지침을 만들지 못한다
- 플러그인 기동 점검(`BotPlugin.preflight_checks()`)은 이때까지 모으는 곳이 없어 돌지
  않았다. 이제 `PreflightSuite.run` 이 덧붙인다

소유자 턴 재기동 안내의 자기 서비스 직접 종료 금지 문구도 프로필
`self_restart_caution` 으로 옮겼다. 비우면 서비스 관리자 이름이 없는 기본 문구다.
launchd 로 도는 봇은 launchctl 을 든 문구를 프로필에 적는다.

## 공통 스킬은 패키지 자산이고 봇 스킬 자리에 링크로 닿는다 (2026-12-17)

- 원본은 `src/slack_cli_agent/assets/skills/<이름>/`. 지금은 `slack-upload`, `block-kit`
- 엔진 `prepare` 가 `<state>/skills/installed/<이름>` 심링크를 만든다(`engine/shared_skills.py`). 같은 이름의 실제 디렉터리가 있으면 봇 사본이라 만들지 않는다. 다른 곳을 가리키는 심링크는 교체한다
- codex·gemini 는 `<workdir>/.agents/skills` 를 `skill_files` 로 잇는다. 실제 디렉터리가 있으면 건드리지 않는다
- 스크립트는 `$SCA_STATE_DIR/credentials.json` 의 `bot_token` 을 읽는다. 토큰을 env 로 넘기지 않는다. `SCA_STATE_DIR` 은 세 엔진 모두 환경에 넣고, claude 의 Bash 자식까지 닿는 것을 실측했다
- 봇 고유 스킬과 소유자 세션 토큰이 필요한 `slack-read` 는 대상이 아니다

## 갈라 놓은 것

- **지식 파일의 두 출처** (2026-09-17, sca-jl4.5). 사람이 쓰는 것은
  `persona/knowledge/`, 학습 배치가 쌓는 것은 `persona/learned/` 다. 파일 이름
  규칙은 같다(`_*.md` 공통, `<채널>.md` 채널별). 프롬프트에는 사람 것이 먼저 오고
  학습 것은 출처를 밝히는 머리말과 함께 뒤에 붙는다.
  가르기 전부터 있던 봇의 옛 파일에는 학습이 붙인 줄이 `persona/knowledge/` 에
  그대로 남아 있다. 계속 실리므로 옮기지 않아도 내용이 사라지지는 않는다. 정정
  항목수 지표는 두 자리를 더해 세므로 가른 날짜에서 수치가 끊기지 않는다.

## 작업자 정의의 정본은 패키지 자산이다

작업자(서브에이전트) 지시문의 정본은 `src/slack_cli_agent/assets/agents/<이름>.md`
하나다. `config/default_agents.py` 가 이것을 읽어 프로필에 `agents` 블록이 없어도
claude 엔진 턴에 기본 작업자를 싣는다. 프로필의 `agents.<이름>` 은 같은 이름의
기본값을 통째로 덮고, `null`·`false` 는 그 기본값을 끈다.

`profiles/agents/*.md` 는 견본 프로필(`profiles/example.example.json`)과 그 견본을
본뜬 운영 프로필이 `"prompt_file": "agents/<이름>.md"` 로 가리키는 자리다. 내용을
따로 두지 않고 정본을 가리키는 심볼릭 링크만 둔다. 두 벌을 따로 두면 한쪽만 고쳐져
어긋나는데 시험이 그것을 잡지 못했다. 이제는 `tests/unit/test_default_agents.py` 가
링크 여부와 대상을 본다. `advisor.md` 는 프로필에서 덮는 견본이 없어 링크도 없다.

기본 작업자의 지시문만 봇별로 바꾸려면 상태 디렉터리 `agents/<이름>.md` 에 파일을
둔다. 프로필을 고치지 않아도 되고 설명·모델·도구는 기본값을 그대로 쓴다. 우선순위는
프로필 `agents.<이름>` → 상태 디렉터리 `agents/<이름>.md` → 패키지 자산이다. 상태
디렉터리 파일은 프롬프트 라이브러리의 `prompts/` 처럼 턴마다 다시 읽어 재기동 없이
반영되고, 있는데 비었거나 못 읽으면 패키지 자산으로 넘어가지 않고 실패한다. 프로필
`prompt_file` 은 프로필을 읽을 때 한 번 읽으므로 고치면 재기동이 필요하다.

패키지 자산과 상태 디렉터리 파일의 `<<STATE_DIR>>`, `<<DATA_DIR>>`, `<<WORK_ROOT>>`, `<<SESSION_LOG_DIR>>` 는
그 봇의 경로로 채운다. 패키지 자산에는 봇 하나에만 맞는 경로·워크스페이스·컨테이너
이름을 쓰지 않는다. `tests/unit/test_default_agents.py` 가 그런 낱말이 없는지 본다.
신지의 slack·vault·probe 지시문은 범용화 전 문구 그대로 `~/.shinji/agents/` 에 있다.

설명·모델·도구까지 바꾸려면 `profiles/agents/` 의 링크를 고치지 말고 상태 디렉터리
같은 운영물 자리에 파일을 두고 프로필 `agents.<이름>` 에 `prompt_file` 을 절대경로로
적는다. 링크를 고치면 설치물(패키지 자산)이 바뀐다.

## 설정에 들어가는 것 (2026-09-15 기준)

프로필 JSON 하나가 그 봇의 전부다. 예시는 `profiles/example.example.json`.

    name, display_name          봇 이름과 표시 이름
    primary_engine/fallback     엔진 타입, 실행 파일, 모델, 소유자용 모델, 옵션, 엔진 홈
    state_dir, work_root        상태 디렉터리와 작업 디렉터리
    data_dir, attach_dir        명부 파일, 첨부 보관
    owner_user_id, owner_dm     소유자
    troubleshoot_channel        보고 채널
    audit_channel               선택. 재기동 결과 보고를 먼저 보낼 채널
    plugins                     조직 전용 확장 모듈 경로
    usage_check_command         사용량 확인 명령. 판정과 알림은 그 명령이 한다
    settings                    RuntimeSettings 덮어쓰기

슬랙 토큰은 여기 없다. 상태 디렉터리의 `credentials.json` 이나 환경변수에서 읽고,
둘 중 실제로 고른 쪽만 연다(`slack/credentials.py`). 위 목록에 적은 대로 해소된 항목이다.

## MCP 서버 자격은 프로필이 들고 있지 않는다 (2026-09-17)

프로필은 토큰 키를 재귀로 거부한다. 다만 `mcp_servers.<이름>.env` 는 MCP 서버가
자기 자격을 받는 유일한 경로라 그 검사에서 면제돼 있다. 그래서 그 자리만 평문
자격이 프로필 파일에 남을 수 있었다. 웹 콘솔이 프로필을 읽고 다시 저장하므로
노출 면이 있다 (sca-dn4).

`env` 와 `headers` 값은 간접 표기로 적는다.

    "env": { "GITHUB_TOKEN": "${env:GITHUB_TOKEN}" }
    "env": { "GITHUB_TOKEN": "${file:~/.config/slack-cli-agent/github-token}" }

    ${env:이름}    봇 프로세스의 환경변수에서 읽는다
    ${file:경로}   파일 내용을 읽고 앞뒤 공백을 버린다. ~ 는 홈으로 편다

규칙은 셋이다.

- **값 전체가 표기일 때만 해석한다.** 값 가운데의 표기는 그대로 둔다. 부분 치환을
  허용하면 오타 하나가 자격을 URL 에 끼워 넣고도 아무것도 실패하지 않는다
- **해석은 엔진 명령을 만들 때 한다.** 로드 때 풀면 프로필 객체가 실제 값을 들게
  되고, 그 객체를 다시 저장하는 경로가 원래 문제다
- **못 찾거나 비면 실패로 낸다.** 빈 자격을 넘기면 MCP 서버의 인증 실패로만 보여
  어디서 온 것인지 안 보인다. 기동 점검 `mcp_credentials` 가 같은 것을 먼저 본다

세 엔진이 같은 자리에서 해석한다. 한 엔진만 해석하면 봇의 엔진을 바꾸는 순간
표기가 그대로 서버에 넘어간다.
