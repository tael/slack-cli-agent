# 코딩 규칙

`slack-cli-agent` 저장소의 코드 작성·테스트·CI·문서 관리 규칙 정본이다. 이 저장소에 코드를 작성하는 에이전트(Claude Code·Codex)와 관리자 1명이 공통으로 따른다.

## 문서 위치와 우선순위

- `AGENTS.md`: 명령, 금지 사항, 규칙 색인만 둔다. 줄 수 상한은 150줄이다.
- `CLAUDE.md`: `@AGENTS.md` 1줄만 둔다.
- `docs/coding-rules.md`: 이 문서가 규칙 정본이다. 규칙의 근거와 배경은 `docs/` 아래 다른 문서 링크로 연결한다.
- `tests/AGENTS.md`: 테스트 관련 규칙만 분리해 둔다.
- `docs/code-review-rules.md`: 이 문서와 중복되는 규칙은 통합하고 ID 참조만 남긴다.

## 규칙 승격 절차

- 같은 지적이 2회 반복되면 린트, 테스트, 훅 같은 자동 검증 장치로 만든다.
- 장치를 추가한 뒤에는 문서 설명을 규칙 ID 1줄로 줄인다.

## 규칙 표

상태 표기 기준은 다음과 같다.

- `기존`: 검증 장치가 이미 적용되어 있다.
- `신규`: 검증 장치를 새로 구현할 예정이다.
- `문서만`: 자동 판정이 불가해 문서와 PR 템플릿으로만 관리한다.

### DOC

| ID | 규칙 | 지키는 방법 | 장치 | 상태 |
| --- | --- | --- | --- | --- |
| DOC-1 | `docs/coding-rules.md` 표에 기재한 장치 경로가 실제로 존재하도록 유지한다. | 규칙 표에 장치 경로를 추가하거나 수정할 때 실제 파일 경로를 적는다. | `tests/unit/test_rules_doc.py` (표 파싱 후 경로 존재 확인) | 기존 |
| DOC-2 | `AGENTS.md` 줄 수를 150줄 이하로 유지한다. | `AGENTS.md`에는 명령, 금지 사항, 규칙 색인만 두고 상세 규칙은 `docs/coding-rules.md`에 적는다. | `tests/unit/test_rules_doc.py` | 기존 |
| DOC-3 | 문서의 상대 링크가 실제 파일을 가리킨다. | 문서를 옮기거나 지울 때 그 문서를 가리키는 링크를 함께 고친다. | `tools/check_docs.py` (policy 검사) | 기존 |
| DOC-4 | 새 문서는 `README.md`·`AGENTS.md`에서 이어지는 문서에 링크하고, 코드 위치를 `파일:줄`로 적지 않는다. | [DOCS.md](../DOCS.md)의 작성 기준을 따른다. 기준선은 `--update`로 낮추기만 한다. | `tools/check_docs.py`, `tools/docs_baseline.json` (policy 검사, 래칫) | 기존 |
| DOC-5 | 문서의 위치·변경·삭제 기준을 지킨다. | [DOCS.md](../DOCS.md)를 따른다. | PR 템플릿, `docs/code-review-rules.md` | 문서만 |

### CODE

| ID | 규칙 | 지키는 방법 | 장치 | 상태 |
| --- | --- | --- | --- | --- |
| CODE-1 | 주석 규약을 준수하고 주석을 영어로 작성한다. | 코드 주석을 영어로 작성하고 저장소 주석 규약에 맞춘다. | `tools/check_comments.py` | 기존 |
| CODE-2 | 식별자에 ASCII 문자만 사용한다. | 변수, 함수, 클래스 등 식별자를 ASCII 문자로 작성한다. | `tools/check_identifiers.py` | 기존 |
| CODE-3 | 함수 복잡도는 15 이하로 유지하고 기존 래칫 기준을 초과하지 않는다. | 새 함수의 복잡도를 15 이하로 작성하고 기존 래칫 수치를 늘리지 않는다. | `tools/check_complexity.py` | 기존 |
| CODE-4 | 모듈 길이는 1000줄 이하로 유지하고 기존 래칫 기준을 초과하지 않는다. | 새 모듈을 1000줄 이하로 작성하고 기존 래칫 수치를 늘리지 않는다. | `tools/check_module_length.py` | 기존 |
| CODE-5 | KST 시간 처리와 원자적 쓰기는 단일 출처 구현만 사용한다. | KST 처리와 원자적 파일 쓰기를 별도로 구현하지 않고 지정된 공통 구현을 호출한다. | `tools/check_kst.py`, `tools/check_atomic_write.py` | 기존 |
| CODE-6 | `noqa`(`noqa: BLE001` 포함)와 `type: ignore`는 사유를 기재해 총량 래칫 이하로 유지하고 불필요한 억제(`RUF100`)를 남기지 않는다. | 억제 주석 추가를 피하고, 불가피한 경우 사유를 기재하며 미사용 억제 주석을 제거한다. | 기존: `pyproject.toml` ruff `select`의 `RUF`(`RUF100`) / 신규: `tools/check_suppressions.py`, baseline (총량 래칫·사유 필수, `noqa: BLE001` 포함) | 신규 |
| CODE-7 | 함수 인자 수는 `PLR0913` 기준 5 이하로 유지하고 기존 래칫 기준을 초과하지 않는다. | 새 함수의 인자 수를 5 이하로 작성하고 기존 래칫 수치를 늘리지 않는다. | `tools/check_args_and_imports.py`, `tools/args_and_imports_baseline.json` (policy 검사, src 대상 함수별 래칫) | 기존 |
| CODE-8 | import 순환을 0건으로 유지하고 함수 내 import(`PLC0415`)는 래칫 기준을 초과하지 않는다. | 모듈 최상단에서 import하고 순환 참조를 만들지 않는다. | `tools/check_import_cycles.py`, `tests/unit/test_import_cycles.py` (policy 검사, 함수 안 import 포함·`TYPE_CHECKING` 제외), `tools/check_args_and_imports.py` (`PLC0415` 파일별 래칫) | 기존 |
| CODE-9 | 모든 `SCA_*` 환경변수는 `docs/env-vars.md` 표에 등록한다. | `SCA_*` 환경변수를 추가하거나 변경할 때 `docs/env-vars.md` 표를 함께 갱신한다. | `test_env_registry.py` | 신규 |
| CODE-10 | 프로필·`settings`·`channels.json`의 모르는 키를 기동 점검에서 검출한다. | 프로필·`settings`·`channels.json`에 미정의 키를 넣지 않는다. 프로필 모르는 키는 경고(`fatal=False`)로, `channels.json` 모르는 키는 경고로 검출한다. 플러그인 키는 `extra` 로 보존되므로 차단하지 않는다. | `ProfileUnknownKeysCheck` (프로필·`settings` 경고, `fatal=False`), `ChannelUnknownKeysCheck` (`channels.json` 경고, `fatal=False`) | 경고 |
| CODE-11 | 같은 기능은 단일 구현으로 유지한다. | `block_text`, `killpg`, JSON 로더 등 동일 기능을 중복 구현하지 않고 공통 구현을 사용한다. | 리팩토링 (`block_text`, `killpg`, JSON 로더) | 신규 |
| CODE-12 | 설치물·운영물 경계를 지켜 조직 고유 채널 ID와 사람 이름을 설치물에 넣지 않는다. | 설치물에 조직 고유 채널 ID나 사람 이름을 넣지 않고 운영 설정으로 분리한다. | `tests/unit/test_bot_names.py` (일부 검사) | 기존(일부) |
| CODE-13 | `except Exception`·`except BaseException`·맨 `except:` 는 허용 경계에서만 쓰고 그 밖은 try 블록이 던지는 구체 예외로 좁힌다. | 새 광범위 예외를 추가하지 않는다. 좁힐 때는 try 블록이 실제로 던지는 예외를 코드로 확인하고, 확신이 없으면 남긴다. | `tools/check_broad_except.py`, `tools/broad_except_baseline.json` (policy 검사, 파일별 래칫), `tests/unit/test_broad_except_ratchet.py` | 기존 |

### TEST

| ID | 규칙 | 지키는 방법 | 장치 | 상태 |
| --- | --- | --- | --- | --- |
| TEST-1 | 테스트 경고는 실패로 처리하고 미등록 마커 사용을 금지한다. | 테스트 경고를 해소하고 새 마커는 `pyproject.toml`에 등록한 뒤 사용한다. | `pyproject.toml` (`filterwarnings=error`), `--strict-markers` | 신규 |
| TEST-2 | 테스트 내 실시계 `sleep`, 폴링, `timeout` 없는 `subprocess` 호출은 래칫 기준을 초과하지 않는다. | 테스트에 실시계 대기와 `timeout` 없는 `subprocess` 호출을 추가하지 않는다. | `tools/check_test_waits.py`, `tools/test_waits_baseline.json`, `tests/unit/test_test_waits_ratchet.py` (policy 검사, 파일별 래칫) | 기존 |
| TEST-3 | 테스트 커버리지는 현재값 기준 하한 이상을 유지한다. | 코드 변경 시 커버리지가 하한 미만으로 내려가지 않도록 테스트를 보완한다. | `pyproject.toml` `[tool.coverage.report] fail_under = 91` (3.14 잡, pytest-cov 가 읽음) | 적용 |
| TEST-4 | 테스트 코드도 CI에서 `mypy` 타입 검사를 통과한다. | `tests/` 코드의 타입 오류를 해소하고 `checks.sh type`을 통과시킨다. | `tools/check_mypy_tests.py`(`checks.sh type`), `tools/mypy_tests_baseline.json` (파일별 오류 수 래칫, src 는 0 건) | 적용 |
| TEST-5 | 실패 테스트를 먼저 작성하고 운영 경로 동작을 확인한다. | 구현 전 실패 테스트를 확인하고, 운영 경로 확인 결과를 PR 템플릿 `Evidence` 칸에 기재한다. | PR 템플릿 `Evidence` 칸 | 문서만 |

### CI

| ID | 규칙 | 지키는 방법 | 장치 | 상태 |
| --- | --- | --- | --- | --- |
| CI-1 | 정책 검사는 `checks.sh policy`로 직접 실행한다. | 변경 후 `checks.sh policy`를 실행해 `kst`, `atomic`, `complexity`, `module`, 신규 래칫 검사를 통과시킨다. | `checks.sh policy` (`kst`, `atomic`, `complexity`, `module`, 신규 래칫) | 신규 |
| CI-2 | `pre-commit`은 stage된 내용만 검사한다. | `.beads/hooks/pre-commit`이 `git checkout-index` 로 index 를 임시 디렉터리에 내보내 `tools/checks.sh` 검사를 돌리는 구조를 유지한다. stage 된 파일이 없으면 내보내지 않는다. 검사는 동시에 돌고, mypy 는 커밋하는 트리의 `.mypy_cache` 를 쓴다. | `.beads/hooks/pre-commit` export, `tests/unit/test_precommit_staged_export.py` | 적용 |
| CI-3 | 필수 체크는 집계 잡 1개로 통합해 관리한다. | 필수 CI 검사를 추가·변경할 때 `tests.yml`의 `required` 잡에 반영한다. | `tests.yml` `required` 잡, branch protection 변경 | 신규 |
| CI-4 | 커밋 메시지에 attribution 줄을 넣지 않는다. | 커밋 메시지 작성 시 attribution 줄을 제외한다. | `.beads/hooks/commit-msg`, `tools/check_commit_msg.py`, `tools/checks.sh`, `tests/unit/test_commit_msg_hook.py` | 기존 |
| CI-5 | 공개 저장소에 비공개 문자열을 포함하지 않는다. | 커밋 전 비공개 문자열이 포함되지 않았는지 `pre-commit`으로 확인한다. | `pre-commit` `blockedLiteralsFile` | 신규 |
| CI-6 | 워크플로와 셸 스크립트는 정적 검사를 통과한다. | 워크플로와 셸 스크립트 수정 후 `checks.sh workflows`, `checks.sh shell`을 실행해 검출 항목을 해소한다. 고칠 수 없는 `zizmor` 지적은 `.github/zizmor.yml`에 이유와 함께 허용한다. | `tools/checks.sh workflows` (`actionlint`, `zizmor`), `tools/checks.sh shell` (`shellcheck`), `.github/zizmor.yml` | 기존 |
| CI-7 | 의존성은 `dependabot`으로 갱신하며 7일 cooldown을 적용한다. | `uv`와 GitHub Actions의 `dependabot` 설정에 7일 cooldown을 유지한다. | `.github/dependabot.yml`, `tests/unit/test_dependabot_config.py` (`uv`, `github-actions`, cooldown 7일) | 기존 |

### DRIFT

| ID | 규칙 | 지키는 방법 | 장치 | 상태 |
| --- | --- | --- | --- | --- |
| DRIFT-1 | `README` 개발 명령을 `checks.sh`와 일치시키고 CLI·엔진·매니페스트 문서 drift를 방지한다. | `checks.sh`, CLI, 엔진, 매니페스트 변경 시 `README`와 관련 문서를 함께 갱신한다. | `README` 수정, 문서 비교 테스트 | 신규 |
| DRIFT-2 | `work_root`와 `max_concurrent` 기본값을 1곳에서만 정의한다. | 해당 기본값을 중복 선언하지 않고 단일 정의를 참조한다. | 버그 수정, 테스트 | 신규 (버그) |

### HYG

| ID | 규칙 | 지키는 방법 | 장치 | 상태 |
| --- | --- | --- | --- | --- |
| HYG-1 | Finder 임시 파일을 저장소에 두지 않고 `assets` 파일 이름을 검사한다. | Finder 임시 파일을 제거하고 `assets` 파일 이름을 식별자 규칙에 맞춘다. | `git rm`, `check_identifiers` 확장 | 신규 |

## 장치가 없는 규칙과 그 이유

- `TEST-5` (실패 테스트 먼저 작성, 운영 경로 확인): 코드나 테스트 실행 결과만으로 실패 테스트 선행 여부와 운영 경로 확인 여부를 자동 판정할 수 없다. 이 때문에 `문서만` 상태로 두고 PR 템플릿의 `Evidence` 칸 기재로 확인한다.
- `DOC-5` (문서 위치·변경·삭제 기준): 내용이 현재 동작과 맞는지, 주제가 겹치는지는 자동으로 판정할 수 없다. PR 템플릿과 AI 리뷰에서 확인한다.

## 상세 규약

CLAUDE.md 에 있던 규약 원문이다. 위 표의 규칙 ID 가 가리키는 상세가 여기 있다.

### 주석 규약 (2026-11-29 사용자 지시, 2026-12-09 한글 금지 추가)  (CODE-1·CODE-2)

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
- pre-commit 훅(`.beads/hooks/pre-commit`)이 커밋마다 위 세 검사를 돌려 막는다. beads 관리 구간 아래에 있다. 계층마다 보는 트리가 다르다 — 훅은 index 를 내보낸 사본(`git checkout-index`)을, 푸시 전 게이트는 `git archive HEAD` 로 커밋된 트리를, CI 는 main 과 머지한 트리를 본다. 그래서 스테이지한 뒤 작업 트리에서만 고친 위반도 훅이 막는다. 훅은 내보낸 사본에서 돌므로 가상환경은 커밋하는 작업 트리의 `.venv` 를 쓴다
- `tests/unit/test_comment_convention.py` 가 같은 검사를 시험으로 돌린다. 검사기의 기본 대상 전부에서 위반 0 이어야 통과한다. 위반이 생기면 이 시험이 실패하니 주석을 고쳐서 통과시킨다. 검사기를 느슨하게 바꿔 통과시키지 않는다
- 커밋 전 검사를 우회하지 않는다. `--no-verify`(`git commit -n`), `core.hooksPath` 조작, `commit-tree`, 훅 파일 삭제·이동·실행권한 제거·덮어쓰기, 푸시 전 게이트를 끄는 `SKIP_PREPUSH_TESTS=` 지정은 `commit_bypass_guard` 가 거부한다(사람은 터미널에서 이 변수를 쓸 수 있다). 검사가 내 변경과 무관한 기존 위반으로 실패하면 그 위반을 고쳐 커밋하거나 실패 출력을 그대로 소유자에게 보고한다
- 커밋하지 않은 변경이 있는 상태로 재기동 마커(`apply-request`)를 쓰지 않는다. 같은 가드가 거부한다. 마커를 쓰면 감독이 작업 트리 그대로 기동해서 어떤 커밋에도 없고 훅이 검사하지 않은 코드가 돌고, 재기동 보고에 작업 트리 변경 표시가 남는다. 순서는 커밋 → 푸시 → 마커다. 이번 기동에 넣지 않을 변경은 `git stash` 로 뺀다
- 워크트리는 `core.hooksPath` 를 상대경로 `.beads/hooks` 로 둔다. 절대경로면 본 트리(다른 브랜치)의 훅이 모든 워크트리에 적용돼 그 브랜치에 없는 검사가 돈다. 훅 자체도 커밋되는 워크트리의 훅으로 위임한다


### 코드 규약 (CODE-3·CODE-4·CODE-5·CODE-7·CODE-8·TEST-2)

- 긴 설계 근거는 `docs/` 에 둔다
- 함수 복잡도(McCabe)는 15 이하. `tools/check_complexity.py` 와 `tests/unit/test_complexity_ratchet.py` 가 `src/`, `tests/`, `tools/` 전체를 잰다. 이미 넘는 함수는 `tools/complexity_baseline.json` 에 현재 값으로 있고 늘면 실패, 줄면 `python3 tools/check_complexity.py --update` 로 기준선을 낮춰야 통과한다. `--update` 는 항목을 더하거나 올리지 않는다
- 모듈 길이는 1000줄 이하. `tools/check_module_length.py` 와 `tests/unit/test_module_length_ratchet.py` 가 같은 방식으로 잰다. 기준선은 `tools/module_length_baseline.json` 이고 줄이면 같은 PR 에서 `python3 tools/check_module_length.py --update` 로 낮춘다
- `src/slack_cli_agent/guard` 아래 새 가드 모듈을 추가하기 전에 `python3 tools/guard_fire_tally.py` 로 최근 7일 가드별 발동(`deny`·`rewrite`·`context`·`error`) 집계를 보고 같은 도구 호출을 이미 판정하는 가드가 있는지와 미발동 가드인지 확인하며, 통과(`allow`)는 어느 가드도 기록하지 않아 집계에 없다. 판정 대상이 중복되면 새 가드 대신 기존 가드를 수정한다. 새 가드를 추가하면 `tools/guard_fire_tally.py` 의 맵에 로그 출처가 있는 가드·기록이 없어 관측 불가인 가드·지원 모듈로 분류해 등록해야 하며, 등록하지 않으면 `tools/check_guard_tally_map.py` 가 `checks.sh policy` 단계에서 실패한다
- 시험의 실시계 대기는 늘리지 않는다(TEST-2). `tools/check_test_waits.py` 가 `tests/` 를 파일별로 세어 `tools/test_waits_baseline.json` 보다 늘면 실패한다. 세는 것은 지연이 있는 `time.sleep`·`asyncio.sleep`(`sleep`), sleep 하는 반복(`poll`, 안의 sleep 은 따로 세지 않는다), `timeout` 없는 `subprocess.run`·`call`·`check_call`·`check_output`(`subprocess-no-timeout`)이다. `sleep(0)` 은 세지 않는다. 줄이면 `python3 tools/check_test_waits.py --update` 로 기준선을 낮춘다
- 함수 인자는 5개 이하(`PLR0913`), 함수 안 import(`PLC0415`)는 줄이는 방향이다. `tools/check_args_and_imports.py` 와 `tests/unit/test_signature_import_ratchet.py` 가 `src/` 를 재고, 기준선은 `tools/args_and_imports_baseline.json` (인자는 함수별, import 는 파일별)이다. 줄이면 `python3 tools/check_args_and_imports.py --update` 로 낮춘다
- import 순환은 0 건. `tools/check_import_cycles.py` 와 `tests/unit/test_import_cycles.py` 가 함수 안 import 까지 포함한 모듈 그래프에서 두 모듈 이상 묶인 순환을 찾는다. `TYPE_CHECKING` 아래 import 와 `importlib.import_module` 호출은 간선이 아니다
- 한국 시간대는 `slack_cli_agent.core.timezones.KST` 하나만 쓴다. `tools/check_kst.py` 와 `tests/unit/test_kst_single_source.py` 가 다른 곳의 고정 오프셋·`Asia/Seoul` 정의를 찾는다. 예외는 표준 라이브러리만 쓰는 훅과 패키지 없이 도는 도구이고 `ALLOWED` 에 이유와 함께 둔다
- 파일 전체 교체 쓰기는 `slack_cli_agent.storage.atomic_file.write_text_atomic` 하나만 쓴다. `tools/check_atomic_write.py` 와 `tests/unit/test_atomic_write_single_source.py` 가 임시 파일에 쓴 뒤 `os.replace`·`rename`·`shutil.move` 로 바꾸는 손수 짠 코드를 찾는다. 예외는 구현 자체이고 `ALLOWED` 에 이유와 함께 둔다

배포·브랜치·이슈 추적 규약은 [docs/dev-workflow.md](/docs/dev-workflow.md), 시험 규칙은 [tests/AGENTS.md](/tests/AGENTS.md) 에 있다.

### 광범위 예외 허용 경계  (CODE-13)

`except Exception` 은 아래 경계에서만 허용한다. 경계는 한 단위의 실패가 다음 단위로 번지지 않게 막는 자리이고, 잡은 뒤 로그·감사 기록·사용자 안내 중 하나를 남긴다.

- 턴 처리 최상위: 한 턴의 실패를 그 턴의 오류 응답으로 바꾸는 자리
- 워커 루프: 상시 도는 루프의 한 회전이 죽어 루프 전체가 멈추지 않게 하는 자리
- 훅 진입점: 외부 프로세스가 부르는 훅이 어떤 실패에도 정해진 종료 코드를 내는 자리
- 슬랙 수신 핸들러: 이벤트 하나의 실패가 소켓 수신을 끊지 않게 하는 자리
- 부가 동작(반응 부착, 진행 표시, 로그 기록): 실패해도 본 동작이 이어지는 것이 의도인 자리. 사유를 코드 옆에 적는다

그 밖의 내부 코드는 `OSError`, `json.JSONDecodeError`, `slack_sdk.errors.SlackApiError`, `subprocess.TimeoutExpired` 처럼 try 블록이 실제로 던지는 예외로 좁힌다. 현재 있는 건수는 `tools/broad_except_baseline.json` 에 파일별로 묶여 있고 줄어들 수만 있다. 좁힌 뒤에는 `uv run --no-sync python tools/check_broad_except.py --update` 로 기준선을 낮춘다. 경계를 새로 늘릴 때는 기준선을 손으로 올려 검토에 보이게 한다.
