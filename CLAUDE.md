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

주석 양을 보려면 `python3 tools/comment_volume.py` 를 쓴다. 파일마다 주석·docstring 이 전체에서 차지하는 비중과 저장소 합계를 낸다. 상한도 판정도 없고 항상 0 으로 끝난다 — 외부 제약을 적은 주석과 코드를 되풀이한 주석을 셈으로 가를 수 없어 게이트로 쓰면 규약이 남기라는 주석을 막는다. 주석을 새로 쓰거나 비중이 높은 파일을 고칠 때 본다.

검사 방법이다.

- `python3 tools/check_comments.py` 로 주석과 docstring 을 검사한다. 경로 인자를 주면 그 파일이나 디렉터리만 본다. 위반 허용 상한은 없다
- 검사기가 모르는 형식이 추적되면 `test_every_tracked_file_is_either_checked_or_listed_as_unchecked` 가 실패한다. 주석 문법이 없는 형식은 그 시험의 목록에 적고, 있는 형식은 검사기에 넣는다
- 두 검사기의 기본 대상은 `git ls-files` 가 내는 추적 파일 전부다. 루트 목록과 예외 목록을 손으로 유지하면 새로 만든 설정 파일이 아무도 지목하지 않아 빠진다. `git archive` export 처럼 저장소가 아닌 곳에서는 `src`·`tests`·`tools` 와 예외 목록으로 되돌아간다
- 읽거나 파싱하지 못한 파일은 위반(`read/unreadable`)으로 보고한다. traceback 으로 끝내면 그 뒤 파일 전부가 아무 표시 없이 검사에서 빠진다
- 식별자 검사의 파일 이름 검사는 코드 파일만 본다. `docs/` 의 한글 문서 이름은 의도한 것이라 대상이 아니다
- `hangul` kind 가 한글 음절·자모·반각·원문자를 잡는다. 읽을 때 NFC 로 정규화하므로 macOS 에서 붙여넣은 분해형도 걸린다
- `.py` 외에 `.sh`, `.bash`, `.zsh`, `.yml`, `.toml`, `.cfg`, `.mk`, `.gitignore`, `ripgreprc`, `Makefile`, `.beads/hooks/` 의 `#`(`.cfg` 는 `;` 도)와 `.html`, `.css`, `.js`, `.ts`, `.plist`, `.xml` 의 `/* */`, `<!-- -->`, `//` 주석을 본다. 줄 머리뿐 아니라 줄 끝 주석도 본다. 확장자가 없는 파일은 이름으로 지목해야 한다 — 접미사만 보는 분기는 그 파일을 아무 표시 없이 건너뛴다
- `<!-- -->` 는 어느 파일형식에 있어도 주석으로 본다. 셸 heredoc 이 쓰는 plist 가 자기 주석을 들고 있고, heredoc 본문을 데이터로 건너뛰면 그 주석을 아무도 안 읽는다
- 따옴표 안의 `#`·`//`, 템플릿 리터럴, 셸 heredoc 본문은 주석이 아니라 데이터라 검사하지 않는다. heredoc 판별에서 산술 시프트와 here-string 은 제외하고, `cat<<EOF` 처럼 공백 없는 형태도 시작으로 본다 — 시작을 놓치면 본문이 코드로 검사돼 오탐이 나고, 오인하면 그 파일 검사가 아무 표시 없이 꺼진다
- heredoc 판별은 셸 파일(`.sh`, `.bash`, `.zsh`, `.beads/hooks/`)에만 적용한다. `.yml` 의 `<<:` 는 머지 키라 heredoc 시작으로 읽으면 그 파일의 나머지가 안 보인다
- `.pyi` 스텁도 파이썬으로 검사한다. 식별자 검사도 같다
- `.html` 의 `//` 는 `<script>` 안에서만 주석으로 본다. 마크업 본문의 `//` 는 사용자 대면 문구다
- `.yml`·`.yaml` 은 토큰 시작 위치의 따옴표만 따옴표로 본다. plain scalar 의 `it's` 를 여는 따옴표로 읽으면 그 뒤 줄 끝 주석이 안 보인다. 셸은 `it's` 가 실제로 따옴표를 열어서 예외다
- `.toml` 의 여러 줄 문자열과 `.yml` 의 block scalar(`|`, `>`) 본문은 데이터라 검사 전에 비운다
- 셸 파일에서 `<!-- -->` 를 볼 때는 heredoc 본문 밖의 따옴표 안을 비운다. `echo "<!-- 안내 -->"` 는 셸이 찍는 문자열이고, heredoc 이 쓰는 plist 의 주석은 주석이다
- `.js`·`.ts` 는 템플릿 리터럴과 정규식 리터럴을 비운 뒤 `//` 를 찾는다. `/it's/` 의 따옴표를 여는 따옴표로 읽으면 그 뒤 주석이 안 보인다
- 셸 파일은 줄을 넘는 따옴표 상태를 이어 간다. 주석이 시작되면 그 줄 끝까지 따옴표를 상태에 넣지 않아 `# don't` 가 뒤 줄을 데이터로 만들지 않고, 파일 끝까지 안 닫히는 따옴표가 있으면 이어 가기를 버리고 줄마다 다시 읽는다 — 오탐보다 미검사가 더 위험하다. 셸 작은따옴표 안에는 이스케이프가 없다
- `.js`·`.ts` 는 줄 끝이 `\` 인 따옴표 문자열만 다음 줄로 이어 가고, 그 밖의 닫히지 않은 따옴표는 줄 끝에서 끝난다. `.yml`·`.toml`·`.cfg` 는 줄 단위로만 본다
- `__pycache__`, `.git`, `.venv`, `node_modules` 건너뛰기는 대상 디렉터리 아래에만 적용한다. 절대경로 전체를 보면 그런 이름 아래에 둔 체크아웃이 위반 0 으로 나온다
- `: <<'EOF'` 와 `true <<EOF` 의 본문은 셸이 버리는 블록 주석이라 데이터로 건너뛰지 않고 검사한다
- 마커 앞에는 공백이나 `;{}()&|` 가 와야 한다. `.toml` 은 예외로 값 바로 뒤의 `#` 도 주석으로 본다
- 닫히지 않은 `/*`, `<!--` 는 파일 끝까지 주석으로 본다. 닫는 기호를 요구하면 그 뒤 내용이 검사에서 빠진다
- `date`·`time`·`ticket`·`srcline`·`measure` kind 는 한국어 기록을 잡으려고 만든 것이라, 영어 주석에서 `measurement`, `127.0.0.1:80`, `(S3)`, `bot.py` 가 걸리지 않게 좁혔다. `bot.py:1234` 꼴 줄 번호 인용은 그대로 잡는다
- 식별자는 ruff `PLC2401`, `PLC2403` 이 잡는다. `ruff check src tests tools` 에서 돈다. `tests/` 면제는 개명이 끝나 없앴다
- `tools/check_identifiers.py` 와 `tests/unit/test_ascii_identifiers.py` 가 `src/`, `tests/`, `tools/` 전체에서 비ASCII 식별자 0 건인지 본다. 파이썬이 아닌 파일도 이름은 본다 — `.sh`, 자료 파일의 한글 이름은 다른 검사가 없다. 기준선 파일과 그것을 쓰는 인자는 없앴다 — 있으면 한글 이름을 허용하는 경로가 된다. ruff 가 못 보는 import 모듈 이름과 파일·디렉터리 이름까지 이쪽이 본다
- pre-commit 훅(`.beads/hooks/pre-commit`)이 커밋마다 위 세 검사를 돌려 막는다. beads 관리 구간 아래에 있다. 계층마다 보는 트리가 다르다 — 훅은 작업 트리를, 푸시 전 게이트는 `git archive HEAD` 로 커밋된 트리를, CI 는 main 과 머지한 트리를 본다. 그래서 스테이지한 뒤 작업 트리에서만 고친 위반은 훅을 통과하고 푸시 전 게이트에서 걸린다. 훅 통과를 커밋 내용이 깨끗하다는 뜻으로 읽지 않는다
- `tests/unit/test_comment_convention.py` 가 같은 검사를 시험으로 돌린다. 검사기의 기본 대상 전부에서 위반 0 이어야 통과한다. 위반이 생기면 이 시험이 실패하니 주석을 고쳐서 통과시킨다. 검사기를 느슨하게 바꿔 통과시키지 않는다
- 커밋 전 검사를 우회하지 않는다. `--no-verify`(`git commit -n`), `core.hooksPath` 조작, `commit-tree`, 훅 파일 삭제·이동·실행권한 제거·덮어쓰기, 푸시 전 게이트를 끄는 `SKIP_PREPUSH_TESTS=` 지정은 `commit_bypass_guard` 가 거부한다(사람은 터미널에서 이 변수를 쓸 수 있다). 검사가 내 변경과 무관한 기존 위반으로 실패하면 그 위반을 고쳐 커밋하거나 실패 출력을 그대로 소유자에게 보고한다
- 커밋하지 않은 변경이 있는 상태로 재기동 마커(`apply-request`)를 쓰지 않는다. 같은 가드가 거부한다. 마커를 쓰면 감독이 작업 트리 그대로 기동해서 어떤 커밋에도 없고 훅이 검사하지 않은 코드가 돌고, 재기동 보고에 작업 트리 변경 표시가 남는다. 순서는 커밋 → 푸시 → 마커다. 이번 기동에 넣지 않을 변경은 `git stash` 로 뺀다
- 워크트리는 `core.hooksPath` 를 상대경로 `.beads/hooks` 로 둔다. 절대경로면 본 트리(다른 브랜치)의 훅이 모든 워크트리에 적용돼 그 브랜치에 없는 검사가 돈다. 훅 자체도 커밋되는 워크트리의 훅으로 위임한다

## 브랜치와 머지

2026-12-10 부터 main 직접 푸시를 쓰지 않는다. 충돌이 잦아 PR 머지로 바꿨다.

- main 은 트렁크이자 보호 브랜치다. 직접 push 하지 않는다. GitHub 보호 설정이 PR 없는 머지, force push, 브랜치 삭제를 막는다
- 모든 변경은 `feat/*`, `fix/*`, `chore/*` 짧은 브랜치에서 작업하고 PR 로 main 에 넣는다. 한 PR 은 한 목적이다
- 머지는 squash merge 를 기본으로 한다. 커밋이 각각 한 목적을 갖게 나눠 둔 PR 은 rebase merge 로 그 분리를 보존한다. PR 본문에 변경 요약과 시험 결과를 적는다
- 머지 조건은 필수 체크 3개 통과다 — `lint`, `unit (3.11)`, `unit (3.14)`. 빨간불인 PR 을 머지하지 않고, 원인을 고친 커밋을 그 브랜치에 올린다
- 리뷰 승인은 요구하지 않는다(승인자 0). 1인 저장소라 작성자가 자기 PR 을 승인할 수 없어 승인 요구가 머지를 막는다. AI 리뷰는 코멘트로만 게시하고 필수 체크로 걸지 않는다 — LLM 판정의 비결정성을 머지 조건으로 만들지 않는다
- 최신 main 동기화를 머지 조건으로 걸지 않는다(strict 끔). 동시 macOS 잡 상한이 5개이고 PR 1건이 2개를 쓰므로, strict 는 머지마다 열린 PR 전부를 재실행시켜 머지를 직렬화한다. 머지 전 조합 검증이 비는 것은 남는 위험이다. 조합 파손이 실제로 나면 그때 켠다
- `cancelled` 로 끝난 잡의 단계 수가 0 이고 러너 이름이 비면 러너를 받지 못한 것이고 실패가 아니다. `gh run rerun <run> --failed` 로 다시 돌린다. 이것을 실패로 집계하면 CI 실패율이 부풀려진다. `rerun-unassigned` 워크플로가 tests run 이 끝날 때 `tools/rerun_unassigned.sh` 로 이것을 판정해 3번째 시도 전까지 자동으로 다시 돌린다. 잡 annotation 에 러너 미할당 문구가 있어야 하고, 실패한 잡이 있거나 새 run 에 밀려 취소됐거나 같은 PR 브랜치에 더 새 run 이 있으면 돌리지 않는다. 러너를 못 받은 run 의 결론은 `cancelled` 가 아니라 `failure` 로 남는다
- 머지된 브랜치는 머지 직후 지운다. 머지되지 않은 브랜치는 남긴다
- 히스토리 재작성과 강제푸시를 하지 않는다. 원격 브랜치는 main 과 PR 브랜치뿐이다. 2026-12-12 에 `deploy` 브랜치를 없앴다(마지막 내용은 태그 `archive/deploy-20261212`)

## 배포

- 운영 절차는 `docs/OPERATIONS.md` 를 따른다. 2026-12-13 부터 머지가 곧 배포다 — 호스트마다 `scripts/autosync.sh` 가 5분마다 운영 체크아웃을 필수 체크를 통과한 `origin/main` 으로 옮기고, 감독이 유휴 때 봇을 재기동한다. `scripts/deploy.sh` 는 롤백과 즉시 반영용으로 남는다
- main 이 트렁크다. 모든 커밋은 PR 머지로 main 에 모이고, 운영 체크아웃(봇 가상환경이 editable 로 가리키는 트리)은 main 에서만 받는다. 코드를 넣는 경로는 `scripts/autosync.sh` 와 `scripts/deploy.sh` 다. 배포는 머지 뒤에만 돈다. 스크립트는 푸시하지 않는다
- 인자 없는 `scripts/deploy.sh` 는 개발 체크아웃 main 의 HEAD 를 배포한다. 개발 트리가 main 이 아니면 중단하고, 대상이 `origin/main` 의 조상이 아니면 배포를 거부한다
- 운영 체크아웃은 upstream 없는 로컬 `main` 에 두고 `.beads/hooks` 를 건다. 그래서 운영에서 직접 커밋하면 pre-commit 이 거부한다. 2026-12-12 까지 운영 `deploy` 브랜치에 직접 커밋한 5건이 main 에 없었고, 그중 2건은 배포의 reset 이 말없이 지웠다. 스크립트는 원격 브랜치·태그 어디에도 없는 운영 커밋이 있으면 옮기지 않고 멈춘다
- 운영 체크아웃이 main 이라 감독의 설치본 갱신 재기동이 켜진다. deploy.sh 는 설치본이 운영 체크아웃인 봇 전부(launchd 감독이 있는 것)를 재기동하고 기동 커밋을 확인한다. 다른 호스트의 봇(서버의 레이·아스카)은 `~/.config/slack-cli-agent/deploy-remotes` 에 적어 두면 같은 단계로 함께 배포한다(`scripts/deploy-remote.sh`)
- 운영 체크아웃을 손으로 체리픽하거나 `git reset` 하지 않는다. 내용은 같고 해시만 다른 커밋이 생기고, 재기동 확인은 그 트리와 그 트리로 뜬 프로세스를 맞춰 봐서 아무도 갱신하지 않은 트리도 일치로 나온다
- 롤백은 `scripts/deploy.sh --to <sha>`. 롤백하면 autosync 가 멈추고(source rollback), 인자 없는 `scripts/deploy.sh` 가 다시 푼다. 되돌릴 지점은 `deploy-rollback-*` 태그로 남긴다. 롤백 대상은 태그나 운영 체크아웃에서 해석하므로 트렁크 조건을 적용하지 않는다
- 배포 전 판정은 `tools/require_checks.sh <커밋>` 이다. main 보호 설정의 필수 체크 목록을 읽어 그 커밋의 check-run 결과가 전부 success 인지 본다. 운영 트리에서 전체 시험을 다시 돌리지 않는다 — CI 가 본 트리와 같은 커밋이고, 운영 트리를 옮긴 뒤 실패해 되돌리는 경로보다 옮기기 전에 막는 쪽이 짧다. 롤백(`--to`)은 이 판정을 건너뛴다 — 이미 운영에 떠 있던 커밋이고 옛 커밋은 check-run 이 남아 있지 않다
- 기동 뒤 `<role>.boot.json` 의 커밋이 대상과 다르면 실패로 끝난다
- 배포 대상은 `~/<상태 디렉터리>/deploy-target.json` 에 남는다. 감독은 그 커밋과 실제로 뜬 커밋이 다르면 재기동 보고에 경고 줄을 붙인다.
- 감독은 설정 `dev_checkout_dir` 의 `main` 도 읽어, 뜬 커밋과 다르면 경고 줄을 붙인다. 배포 기록이 아예 없던 상태로 운영이 옛 커밋으로 떠 있는 경우는 이쪽이 잡는다. `main` 을 못 읽으면 마지막으로 받아 둔 `origin/main` 으로 비교하고 그 사실을 로그에 남기며, 둘 다 못 읽으면 경고 없이 넘어간다
- 배포와 롤백 모두 턴 안에서는 `nohup` 으로 떼어 돈다. 재기동이 워커를 내리면서 그 턴을 끊어, 턴에 매달린 프로세스는 기동 확인 단계 전에 사라진다

## 코드 규약

- 사용자 대면 문자열, 로그, 예외 메시지는 한국어로 쓴다
- 긴 설계 근거는 `docs/` 에 둔다
- 새 동작은 실패하는 시험을 먼저 만들고 실제로 실패하는 것을 확인한 뒤 구현한다. 구현 뒤 판정을 되돌려 시험이 실패하는지 다시 잰다
- 개발 작업은 검증까지가 한 단위다. 시험 통과·머지·설정 반영으로 완료 보고하지 않는다. 반영한 동작이 실제 실행(운영 턴 또는 sim)에서 의도한 경로로 돌았는지 audit·transcript·로그로 확인하고, 확인하지 못한 것은 미확인으로 적는다
- 함수 복잡도(McCabe)는 15 이하. `tools/check_complexity.py` 와 `tests/unit/test_complexity_ratchet.py` 가 `src/`, `tests/`, `tools/` 전체를 잰다. 이미 넘는 함수는 `tools/complexity_baseline.json` 에 현재 값으로 있고 늘면 실패, 줄면 `python3 tools/check_complexity.py --update` 로 기준선을 낮춰야 통과한다. `--update` 는 항목을 더하거나 올리지 않는다
- 모듈 길이는 1000줄 이하. `tools/check_module_length.py` 와 `tests/unit/test_module_length_ratchet.py` 가 같은 방식으로 잰다. 기준선은 `tools/module_length_baseline.json` 이고 줄이면 같은 PR 에서 `python3 tools/check_module_length.py --update` 로 낮춘다
- 한국 시간대는 `slack_cli_agent.core.timezones.KST` 하나만 쓴다. `tools/check_kst.py` 와 `tests/unit/test_kst_single_source.py` 가 다른 곳의 고정 오프셋·`Asia/Seoul` 정의를 찾는다. 예외는 표준 라이브러리만 쓰는 훅과 패키지 없이 도는 도구이고 `ALLOWED` 에 이유와 함께 둔다
- 파일 전체 교체 쓰기는 `slack_cli_agent.storage.atomic_file.write_text_atomic` 하나만 쓴다. `tools/check_atomic_write.py` 와 `tests/unit/test_atomic_write_single_source.py` 가 임시 파일에 쓴 뒤 `os.replace`·`rename`·`shutil.move` 로 바꾸는 손수 짠 코드를 찾는다. 예외는 구현 자체와 표준 라이브러리만 쓰는 훅(`guard/plan_start.py`)이고 `ALLOWED` 에 이유와 함께 둔다

## 명령

- 가상환경 `.venv` (`uv sync --extra dev`). 맨 `python3` 는 홈브루 쪽이라 쓰지 않는다
- 시험 `uv run --no-sync python -m pytest tests`. `-n 12` 는 pyproject addopts 에 있다. CI 는 `tests/real_cli` 를 뺀 전부(`tests/unit`, `tests/engine`, `tests/integration`, `tests/shadow`, `tests/test_handoff_claim.py`)를 돈다. 워커 수는 러너 코어 수(`SCA_PYTEST_WORKERS=auto`), 커버리지는 3.14 잡에서만 잰다 — 3.11 은 커버리지 트레이스 훅 설치 경합으로 스레드가 시작 시 죽는다(CPython gh-98257). 이 범위는 엔진 CLI, 로그인, 요금 없이 돈다
- 검사는 `tools/checks.sh` 하나로 정의한다. 하위 명령은 `lint`, `type`, `comments`, `identifiers`, `test` 다. pre-commit 훅, 푸시 전 게이트, CI 가 모두 이 스크립트만 부른다 — 훅과 CI 가 다른 룰을 보는 일을 구조로 막는다. 새 검사도 워크플로에 직접 쓰지 않고 이 스크립트에 넣는다
- 린트 `tools/checks.sh lint`. 켤 규칙은 pyproject `[tool.ruff.lint] select`. CI 는 uv.lock 에 고정한 판(`uv run --no-sync ruff check src tests tools`)으로 막는다. `tools` 는 검사기가 있는 곳이라 같은 규칙으로 본다
- 타입 `uv run --no-sync mypy src`. 오류 0 건을 유지한다. pre-commit 훅(`.beads/hooks/pre-commit`)과 CI 가 오류가 있으면 막는다. 시험까지는 `uvx --with pytest mypy src tests`. pytest 를 빼면 fixture 표기가 풀려 없는 오류가 수백 건 나온다
- 시험 안에서 pytest 를 다시 띄우지 않는다. CI 러너는 코어가 적고 바깥 suite 가 `-n 12` 로 돌아, 안쪽 pytest 가 느려지면 바깥 시험의 `--timeout` 이 먼저 터지고 자식이 안 죽어 job 15분을 그대로 쓴다. 외부 명령을 띄우는 시험은 `subprocess` 에 `timeout` 을 붙여 자식이 먼저 죽게 둔다
- 푸시 전 검사 `tools/prepush-tests.sh`. pre-push 훅이 부른다. 추적 파일만 담은 export 로 unit 을 돌리고, 그 위에 CI 의 판정 조건 두 축을 본다 — `origin/main` 과 머지했을 때 충돌하는지를 본다. 하한 판 재실행은 없앴다 — `.python-version` 이 `requires-python` 하한과 같아 로컬 `.venv` 자체가 하한 판이다. CI 최신 판(3.14)은 로컬에 있을 때만 함께 돈다(아래 이슈 추적 절). 없는 머신에서는 전체 시험 통과가 CI 통과를 뜻하지 않는다
- 충돌이 있으면 푸시를 막는다. GitHub 이 `refs/pull/N/merge` 를 만들지 못해 run 이 생성되지 않고, PR 에는 실패가 아니라 체크 0건으로 뜬다. 체크가 없는 것을 통과나 설정 오류로 읽지 않는다 — `gh pr view N --json mergeable` 을 본다

## 이슈 추적

- 작업 추적은 bd(beads). 상세는 `bd prime`
- 커밋과 푸시는 지시가 있을 때만 한다
- main 의 ref 갱신은 `.beads/hooks/reference-transaction` 이 본다. pre-commit 이 안 도는 cherry-pick·revert·비ff merge·rebase 도 새 커밋이 origin 쪽 ref 에서 닿지 않으면 거부한다. 운영 체크아웃을 옮기는 autosync·deploy 의 `merge --ff-only`·`checkout -B main <sha>`·`reset` 은 origin 커밋이라 통과한다(두 스크립트는 `core.hooksPath=/dev/null` 로 훅 없이도 돈다)
- 푸시 전 게이트는 최하한 판(3.11)과 함께 `uv python find 3.14` 가 있으면 CI 최신 판(3.14)을 `.venv-3.14` 에서 병렬로 돌린다. 없으면 경고만 내고 하한 판만 돈다
