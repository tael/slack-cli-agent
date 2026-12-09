# slack-cli-agent 작업 지침

## 방향 (2026-09-15 사용자 지시)

설치하면 바로 쓸 수 있는 패키징을 지향한다. 소스코드와 쓰는 사람이 고쳐 가는 영역을 나눠 관리한다.

    설치물   pip 로 설치되는 것. `src/slack_cli_agent/` 와 패키지에 동봉하는 기본 자료
    운영물   봇마다 달라지는 것. 프로필 JSON, 상태 디렉터리, 플러그인 모듈

그 봇에만 해당하는 값이나 문구를 설치물에 넣지 않고, 설치물 갱신이 운영물을 덮어쓰지 않게 한다.
경계 상세와 지금 어긋난 것은 [docs/packaging-boundary.md](docs/packaging-boundary.md). 새 파일 위치를 정할 때 먼저 본다.

## 원본이 동작의 기준

- 이 저장소는 `~/Projects/mametchi-slack-bot/bot.py` 를 다시 쓴 것이다. 읽기 전용으로 참조한다
- 기능이 안 돌면 원인을 추정하기 전에 원본의 같은 기능과 대조한다
- 원본과 다르게 할 이유는 커밋 메시지나 `docs/` 에 적는다. 이유 없는 차이는 옮기다 생긴 차이로 본다

## 주석 규약 (2026-11-29 사용자 지시, 2026-12-09 한글 금지 추가)

코드는 로그가 아니다. 반드시 필요한 주석만 남긴다. 이 절은 `docs/` 의 옛 서술("실측 근거를 주석으로 남긴다")보다 우선한다.

남기는 주석은 아래 하나에 해당할 때뿐이다.

- 코드만 읽어서는 알 수 없는 외부 제약. 다른 시스템의 응답 형식, API 제한, 라이브러리 동작
- 그 값이나 분기를 고르지 않으면 깨지는 반례. 조건 하나로 쓴다
- 코드와 반대로 읽히기 쉬운 의도. 이름을 고쳐서 해소되면 이름을 고치고 주석은 쓰지 않는다

docstring 도 위 세 조건으로 가린다. 이름과 타입이 이미 말하는 내용을 다시 적은 docstring 은 지운다.

지우는 주석이다. 새로 쓰지도 않는다.

- 날짜, 시각, 사건 서술, 측정 수치, 건수, 지시 받은 날의 기록. 값의 근거가 필요하면 `docs/` 나 커밋 메시지에 둔다
- `sca-xxx`, `B51` 같은 식별자와 다른 저장소의 `bot.py:1234` 꼴 줄 번호 인용
- 바로 아래 코드, 상수 이름, 인자 이름이 이미 말하는 내용
- `# ----` 구분선, 구역 제목, 빈 주석
- 앞으로 할 계획, 쓰이지 않는 값이라는 안내

지킬 것이다.

- 코드를 고치면 그 위 주석이 지금도 맞는지 같은 커밋에서 확인한다. 어긋난 주석은 틀린 문서다
- 상수 주석은 그 상수 바로 위에 붙인다. 다른 상수 위에 붙은 주석은 옮기거나 지운다
- 주석, docstring, 식별자에 한글을 쓰지 않는다. 짧은 영어로 쓴다. `# noqa`, `# type: ignore`, `# pragma` 같은 지시 주석은 형식만 면제되고 한글 금지는 그 뒤에도 적용된다
- 문자열 리터럴은 이 금지의 대상이 아니다. 사용자 대면 문구와 로그는 아래 코드 규약대로 한국어로 쓴다
- 한국어 문자열을 주석으로 설명할 때 그 문구를 인용하지 않는다. 그 문자열을 담은 상수 이름으로 가리킨다
- 측정으로 정한 값은 주석 대신 `docs/` 문서 이름 하나를 괄호로 적는다. 그 문서 이름이 한글이면 문서를 영문 이름으로 바꾼다

검사 방법이다.

- `python3 tools/check_comments.py` 로 주석과 docstring 을 검사한다. 경로 인자를 주면 그 파일이나 디렉터리만 본다. 위반 허용 상한은 없다
- `hangul` kind 가 한글 음절·자모·반각·원문자를 잡는다. 읽을 때 NFC 로 정규화하므로 macOS 에서 붙여넣은 분해형도 걸린다
- `.py` 외에 `.sh`, `.bash`, `.zsh`, `.yml`, `.toml`, `.cfg`, `.gitignore`, `ripgreprc`, `.beads/hooks/` 의 `#`(`.cfg` 는 `;` 도)와 `.html`, `.css`, `.js`, `.ts` 의 `/* */`, `<!-- -->`, `//` 주석을 본다. 줄 머리뿐 아니라 줄 끝 주석도 본다. 확장자가 없는 파일은 이름으로 지목해야 한다 — 접미사만 보는 분기는 그 파일을 아무 표시 없이 건너뛴다
- 따옴표 안의 `#`·`//`, 템플릿 리터럴, 셸 heredoc 본문은 주석이 아니라 데이터라 검사하지 않는다. heredoc 판별에서 산술 시프트와 here-string 은 제외한다 — 시작으로 오인하면 그 파일 검사가 아무 표시 없이 꺼진다
- `date`·`time`·`ticket`·`srcline`·`measure` kind 는 한국어 기록을 잡으려고 만든 것이라, 영어 주석에서 `measurement`, `127.0.0.1:80`, `(S3)`, `bot.py` 가 걸리지 않게 좁혔다. `bot.py:1234` 꼴 줄 번호 인용은 그대로 잡는다
- 식별자는 ruff `PLC2401`, `PLC2403` 이 잡는다. `ruff check src tests` 와 CI 의 tools 전용 줄에서 돈다. `tests/` 면제는 개명이 끝나 없앴다
- `tools/check_identifiers.py` 와 `tests/unit/test_ascii_identifiers.py` 가 `src/`, `tests/`, `tools/` 전체에서 비ASCII 식별자 0 건인지 본다. 기준선 파일과 그것을 쓰는 인자는 없앴다 — 있으면 한글 이름을 허용하는 경로가 된다. ruff 가 못 보는 import 모듈 이름과 파일·디렉터리 이름까지 이쪽이 본다
- pre-commit 훅(`.beads/hooks/pre-commit`)이 커밋마다 위 세 검사를 돌려 막는다. beads 관리 구간 아래에 있다
- `tests/unit/test_comment_convention.py` 가 같은 검사를 시험으로 돌린다. 검사기의 기본 대상 전부에서 위반 0 이어야 통과한다. 위반이 생기면 이 시험이 실패하니 주석을 고쳐서 통과시킨다. 검사기를 느슨하게 바꿔 통과시키지 않는다
- 커밋 전 검사를 우회하지 않는다. `--no-verify`(`git commit -n`), `core.hooksPath` 조작, `commit-tree`, 훅 파일 삭제·이동·실행권한 제거·덮어쓰기는 `commit_bypass_guard` 가 거부한다. 검사가 내 변경과 무관한 기존 위반으로 실패하면 그 위반을 고쳐 커밋하거나 실패 출력을 그대로 소유자에게 보고한다
- 커밋하지 않은 변경이 있는 상태로 재기동 마커(`apply-request`)를 쓰지 않는다. 같은 가드가 거부한다. 마커를 쓰면 감독이 작업 트리 그대로 기동해서 어떤 커밋에도 없고 훅이 검사하지 않은 코드가 돌고, 재기동 보고에 작업 트리 변경 표시가 남는다. 순서는 커밋 → 푸시 → 마커다. 이번 기동에 넣지 않을 변경은 `git stash` 로 뺀다
- 워크트리는 `core.hooksPath` 를 상대경로 `.beads/hooks` 로 둔다. 절대경로면 본 트리(다른 브랜치)의 훅이 모든 워크트리에 적용돼 그 브랜치에 없는 검사가 돈다. 훅 자체도 커밋되는 워크트리의 훅으로 위임한다

## 코드 규약

- 사용자 대면 문자열, 로그, 예외 메시지는 한국어로 쓴다
- 긴 설계 근거는 `docs/` 에 둔다
- 새 동작은 실패하는 시험을 먼저 만들고 실제로 실패하는 것을 확인한 뒤 구현한다. 구현 뒤 판정을 되돌려 시험이 실패하는지 다시 잰다

## 명령

- 가상환경 `.venv` (`uv sync --extra dev`). 맨 `python3` 는 홈브루 쪽이라 쓰지 않는다
- 시험 `uv run --no-sync python -m pytest tests`. `-n 12` 는 pyproject addopts 에 있다. CI 는 `tests/real_cli` 를 뺀 전부(`tests/unit`, `tests/engine`, `tests/integration`, `tests/shadow`, `tests/test_handoff_claim.py`)를 커버리지 보고와 함께 돈다. 이 범위는 엔진 CLI, 로그인, 요금 없이 돈다
- 린트 `uvx ruff check src tests`. 켤 규칙은 pyproject `[tool.ruff.lint] select`. CI 는 uv.lock 에 고정한 판(`uv run --no-sync ruff check src tests`)으로 막는다
- 타입 `uv run --no-sync mypy src`. 오류 0 건을 유지한다. pre-commit 훅(`.beads/hooks/pre-commit`)과 CI 가 오류가 있으면 막는다. 시험까지는 `uvx --with pytest mypy src tests`. pytest 를 빼면 fixture 표기가 풀려 없는 오류가 수백 건 나온다
- 푸시 전 검사 `tools/prepush-tests.sh`. pre-push 훅이 부른다. 추적 파일만 담은 export 로 unit 을 돌리고, 그 위에 CI 의 판정 조건 두 축을 본다 — `origin/main` 과 머지했을 때 충돌하는지, `requires-python` 하한 판(지금 3.11)에서 통과하는지. 로컬 `.venv` 는 그 하한도 CI 최신 판도 아니라 전체 시험 통과가 CI 통과를 뜻하지 않는다
- 충돌이 있으면 푸시를 막는다. GitHub 이 `refs/pull/N/merge` 를 만들지 못해 run 이 생성되지 않고, PR 에는 실패가 아니라 체크 0건으로 뜬다. 체크가 없는 것을 통과나 설정 오류로 읽지 않는다 — `gh pr view N --json mergeable` 을 본다

## 이슈 추적

- 작업 추적은 bd(beads). 상세는 `bd prime`
- 커밋과 푸시는 지시가 있을 때만 한다
