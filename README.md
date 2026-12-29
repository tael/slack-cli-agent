# slack-cli-agent

로컬에 설치된 CLI 에이전트를 슬랙에 연결하는 범용 어댑터.

슬랙에서 받은 말을 CLI 에이전트에게 전달하고, 그 답을 슬랙 표기로 되돌린다.
설정 파일만으로 자기 봇을 만든다. 코드에 조직 고유값을 두지 않는다.

- 엔진은 claude, codex, gemini 를 지원한다. 주 엔진이 막히면 fallback 엔진으로 넘긴다
- 소켓 모드로 접수하는 ingress 프로세스와 작업 큐를 소비하는 worker 프로세스가 나뉘어 있다
- 채널마다 모델·응답 정책·권한을 따로 준다
- 기본 권한은 읽기 전용이다. 쓰기 도구는 프로필과 채널 설정으로 연다

## 지원 OS

macOS 와 Linux 만 지원한다. 파일 잠금(`fcntl`)과 프로세스 그룹 종료(`os.killpg`)가 POSIX 전용 API 라
네이티브 Windows 에서는 CLI 를 불러오는 단계에서 실패한다. Windows 는 WSL2 안에서 쓴다.

## 연동 방식

슬랙 연동은 수신과 발신이 다른 경로다.

    수신   앱 토큰(xapp)으로 소켓 모드 연결을 연다. 공개 URL 과 서명 검증이 필요 없다
    발신   봇 토큰(xoxb)으로 Web API(chat.postMessage 등)를 호출한다. 소켓과 무관한 HTTPS 요청이다

소켓 모드는 수신 전용이다. 소켓으로 메시지를 보내는 길은 Legacy RTM 뿐이고 granular
권한 앱은 RTM 을 쓸 수 없다.

이 조합을 고르는 기준이다.

- 사람이 슬랙에서 에이전트를 부르는 구조면 수신 경로가 필요하다. MCP 서버로는 안 된다.
  MCP 도구는 에이전트가 호출할 때만 도는 조회라 이벤트를 받지 못한다
- 알림만 내보내면 Incoming Webhook 이 더 짧다. 스레드 답글·메시지 수정·파일 업로드가
  필요하면 Web API 를 쓴다
- 소켓 모드는 공개 엔드포인트가 없는 사내망·개인 장비에 맞는다. 대가는 프로세스 상주다.
  서버리스로 인스턴스를 0 으로 내리려면 Events API(HTTP 수신)가 필요하고 이 저장소는
  그 모드를 제공하지 않는다

## 요구 사항

- Python 3.11 이상
- 붙일 CLI 에이전트 바이너리 (claude, codex, gemini 중 하나 이상)
- 슬랙 앱의 봇 토큰(`xoxb-`)과 앱 토큰(`xapp-`). 봇 토큰은 발신과 조회용, 앱 토큰은 소켓 모드 수신용이다

## 설치

    git clone https://github.com/tael/slack-cli-agent.git
    cd slack-cli-agent
    python3.15 -m venv .venv      # .python-version 에 고정한 판. 봇 가상환경도 같은 판으로 만든다
    .venv/bin/pip install -e ".[dev]"

`[dev]` 없이 설치하면 실행은 되지만 테스트 도구(pytest, pytest-xdist, mypy, ruff)가
빠진다.

## 빠른 시작

1. 프로필과 상태 디렉터리를 만든다.

        .venv/bin/slack-cli-agent init --name mybot

   `<프로필 디렉터리>/mybot.json` 과 상태 디렉터리 `~/.mybot` 이 생긴다.
   프로필 항목은 [profiles/example.example.json](profiles/example.example.json) 을 참고한다.
   엔진 바이너리 경로, 모델, `owner_user_id`, `troubleshoot_channel` 을 자기 값으로 채운다.

2. 슬랙 토큰을 둔다. 상태 디렉터리의 `credentials.json` 에 넣거나
   `SLACK_BOT_TOKEN`·`SLACK_APP_TOKEN` 환경변수로 준다.

        cat > ~/.mybot/credentials.json <<'EOF'
        {"bot_token": "xoxb-...", "app_token": "xapp-1-..."}
        EOF
        chmod 600 ~/.mybot/credentials.json

3. 슬랙 앱을 만든다. [slack-apps/_template.json](slack-apps/_template.json) 이
   필요한 스코프와 이벤트 구독을 담은 매니페스트 원형이다. 소켓 모드를 켜고
   워크스페이스에 설치한다.

4. 기동 전 점검과 DB 마이그레이션을 돌린다.

        .venv/bin/slack-cli-agent preflight --profile mybot
        .venv/bin/slack-cli-agent migrate --profile mybot

5. 두 프로세스를 띄운다.

        .venv/bin/slack-cli-agent ingress --profile mybot
        .venv/bin/slack-cli-agent worker --profile mybot

봇을 채널에 초대하고 멘션하면 답한다.

## 명령

| 명령 | 하는 일 |
|---|---|
| `init` | 프로필 뼈대와 상태 디렉터리 구조를 만든다 |
| `preflight` | 기동 전 점검을 실행한다 |
| `migrate` | DB 마이그레이션을 실행한다 |
| `channels` | 등록된 채널 목록을 본다 |
| `secure-input` | 소유자에게 보안 입력 버튼을 올린다. 입력 값은 키체인 <프로필 이름>/<대상> 에 저장된다 |
| `secure-reveal` | 소유자에게 키체인 값 보기 버튼을 올린다. 값은 팝업에만 보이고 채팅에 남지 않는다 |
| `link-button` | 스레드에 링크 열기 버튼을 올린다. 버튼을 누르면 주소가 브라우저로 열린다 |
| `agy-run` | gemini 작업자용 agy 호출. 타임아웃과 출력 상한을 걸고, 한도·타임아웃이면 폴백 표식을 낸다 |
| `ingress` | 슬랙 이벤트 접수 프로세스를 띄운다 |
| `worker` | 작업 큐를 소비하는 워커 프로세스를 띄운다 |
| `learn` | 하루치 응답 기록을 분석해 학습 제안을 만들고 반영한다 |
| `rewrite` | 이미 올린 메시지를 교정본 파일 내용으로 바꿔 쓴다 |
| `web` | 설정과 지표를 보는 웹 콘솔을 띄운다 |
| `supervise` | 재기동 요청 표식을 집어 봇을 재기동하고 결과를 소유자 DM 으로 알린다 |
| `canary` | 배포 뒤 시험 요청 하나를 가짜 슬랙에서 운영과 같은 경로로 처리하고 판정을 출력한다 |
| `sim` | 슬랙 없이 요청 하나를 운영과 같은 경로로 처리하고 답을 출력한다 |
| `release` | 릴리스 wheel 을 봇별 불변 디렉터리에 설치하고 current 를 바꿔 재기동한다 |
| `profile` | 프로필의 비밀 아닌 엔진 옵션을 읽고 바꾼다 |

각 명령의 인자는 `slack-cli-agent <명령> --help` 로 본다.

## 개발

    tools/checks.sh                               # 린트·타입·규약·시험 전체. 훅·push 게이트·CI 와 같은 정의
    tools/checks.sh test tests/unit/<파일>.py     # 시험만, 범위를 바꿔서
    .venv/bin/pytest tests/real_cli -m real_cli   # 실제 CLI 를 부르는 시험. 따로 지정해야 돈다

검사의 정의는 `tools/checks.sh` 한 곳에 있다. `ruff`·`mypy`·`pytest` 를 직접 부르면
훅과 CI 가 보는 검사와 어긋날 수 있다.

`tests/conftest.py` 가 실제 홈 경로 접근을 차단하고 자격 환경변수를 비운다.
시험이 운영 상태 파일을 건드리거나 실행한 셸의 토큰을 읽지 않는다.

## 구조

    src/slack_cli_agent/config/    Profile, EngineSpec, ChannelRegistry, StatePaths
    src/slack_cli_agent/core/      요청 파이프라인, RequestContext, 예외 계층
    src/slack_cli_agent/engine/    claude·codex·gemini 어댑터, fallback 전환
    src/slack_cli_agent/slack/     접수(소켓 수신), 발신(Web API), 표기 변환, 자격, 응답 정책
    src/slack_cli_agent/jobs/      작업 큐와 워커 하트비트
    src/slack_cli_agent/storage/   SQLite 저장소와 마이그레이션
    src/slack_cli_agent/web/       설정·지표 웹 콘솔
    tests/                         격리 conftest 와 단위 시험

새 엔진을 붙일 때 본체를 고치지 않는다. `engine/base.py` 를 구현하고
`engine/registry.py` 에 등록한다.

## 설정과 비밀값

민감 정보는 저장소에 두지 않는다. 프로필(`profiles/*.json`), 슬랙 앱 매니페스트
정본(`slack-apps/*.json`), 프롬프트(`prompts/*.md`), 페르소나(`persona/`)는
`.gitignore` 로 제외돼 있고 저장소에는 예시와 템플릿만 둔다.

## 문서

설계 문서는 [docs/](docs/) 에 있다. 한국어로 쓰였다.

| 문서 | 내용 |
|---|---|
| [마이그레이션·설정 가이드](docs/마이그레이션-가이드.md) | 기존 단일 파일 봇을 이 엔진으로 옮기거나 새 조직에 봇을 세우는 절차와 층별 배치 |
| [02-PRD.md](docs/02-PRD.md) | 제품 요구사항 |
| [03-TRD.md](docs/03-TRD.md) | 기술 설계 |
| [엔진-보장-축.md](docs/엔진-보장-축.md) | 엔진별로 무엇이 보장되고 무엇이 안 되는지 |
| [packaging-boundary.md](docs/packaging-boundary.md) | 패키지 기본값과 상태 디렉터리 override 경계 |
| [interactive-dm-session.md](docs/interactive-dm-session.md) | 오너 DM 턴을 대화형 claude 로 돌리는 옵션, 감사 필드, 되돌리기 |

## 라이선스

MIT. [LICENSE](LICENSE) 참고.
