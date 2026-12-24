# 종료 검수 완화 막기

종료 검수(finish review)를 덜 막게 만드는 변경을 PR 단계와 실행 단계에서 드러낸다.

## 현재 상태

`guard-gate` 워크플로는 PR마다 실행되지만 필수 체크는 아니다. GitHub은 공개 저장소의 `pull_request_target`을 기본 정책으로 차단하며([GitHub 안내](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target#default-policy-for-pull_request_target)), 저장소의 Actions 정책 `guard-gate: allow pull_request_target`이 `.github/workflows/guard-gate.yml`에만 이 트리거를 허용한다. 이 정책은 저장소 파일이 아니라 저장소 설정(Settings > Actions > Policies)에 있다. 정책을 지우거나 워크플로 파일 이름을 바꾸면 실행이 `startup_failure`로 끝난다.

## PR 검사 (`guard-gate`)

`.github/workflows/guard-gate.yml` 이 `pull_request_target` 으로 돌고, 기본 브랜치의 `tools/guard_gate.py` 로 판정한다. PR 코드는 체크아웃도 실행도 하지 않고 GitHub API 로 읽어 `ast` 로만 해석한다.

완화로 보는 변경

- `.github/**`, `tools/guard_gate.py`, `tests/unit/test_guard_gate.py`, `tests/unit/test_rule_corpus.py`, `tools/require_checks.sh` 의 모든 변경
- `guard/review_rules.py` : 규칙 삭제, 판정 함수 변경, 모드 block 해제, `max_blocks` 신설 또는 감소
- `review_rules.py`, `finish_review.py`, `vocab.py` : 모듈 수준의 `re.compile`, 숫자 상수, 정규식을 만드는 데 쓰인 같은 파일 상수의 변경 또는 삭제
- `tests/corpus/**/*.jsonl` : `"expect": "block"` 행의 삭제 또는 변경
- 감시 파일의 삭제·이름 변경, 해석 실패, 잘린 파일 목록

통과하는 변경 : log 에서 block 으로, 규칙·상수 추가, 안내 문구 수정.

### 해제 조건

`tools/guard_gate.py` 의 `REVIEWER_IDS`(GitHub 사용자 ID)에 든 검토자의 마지막 리뷰가 다음을 모두 만족해야 한다.

- APPROVED 이고 대상 커밋이 현재 head
- 본문에 `missed=0 sample=N`(N 은 1 이상) 한 줄
- 작성자와 다른 계정

목록은 지금 비어 있어 완화 PR 은 항상 실패로 남는다. 리뷰는 워크플로를 다시 띄우지 않으므로 승인 뒤 `guard-gate` 잡을 재실행한다.

## 실행 중 환경변수

`guard/finish_env_diff.py` 가 환경변수로 바뀐 값을 기본값과 비교한다(규칙 모드, 재작성 예산, 규칙별 상한, 모델 검증 끔, 출력 검사 모드). 설정은 무시하지 않고 그대로 적용한다. 완화 방향이면 다음 두 가지를 남긴다.

- 종료 훅 : `finish-hook-verify.jsonl` 에 `env_loosened` 행
- 워커 기동 : 소유자 알림 1건

owner 턴에 봇이 넣는 검증 상한 1 은 기본값으로 본다. 프로필 설정 값과 `SCA_VERIFY_NESTED` 는 비교하지 않는다.

## 막지 못하는 것

- `guard-gate`는 필수 체크가 아니므로 실패해도 PR을 머지할 수 있다.
- 필수 체크로 등록해도 관리자 권한 토큰은 그 항목을 지울 수 있다
- 함수 본문을 고쳐 약하게 만드는 변경은 말뭉치 행이 `test_rule_corpus.py` 에서 깨질 때만 잡힌다
- `finish_checks.py`, `finish_hook.py`, `asked_check.py`, `finish_env_diff.py`, 환경 구성 코드는 감시 대상이 아니다
- PR 이 같은 이름(`guard-gate`)의 잡을 가진 워크플로를 새로 넣으면 그 결과가 필수 체크를 대신할 수 있는지는 확인하지 않았다. 원래 검사는 `.github/` 변경으로 실패한다

## 필수 체크로 올리기 전에 할 일

`tools/require_checks.sh` 는 브랜치 보호의 필수 체크 목록 전부를 main 커밋에서 찾는다. `guard-gate` 는 PR 에서만 돌아 main 커밋에는 결과가 없으므로, 브랜치 보호에만 추가하면 배포가 `guard-gate=없음` 으로 멈춘다. 배포 검사에서 이 항목을 어떻게 다룰지 먼저 반영하고 브랜치 보호를 바꾼다.
