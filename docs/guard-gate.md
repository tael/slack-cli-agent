# 종료 검수 완화 드러내기와 개선 후보 PR 제한

종료 검수(finish review)를 덜 막게 만드는 변경을 PR 단계와 실행 단계에서 드러낸다. 개선 후보 이슈의 PR 은 평가 기준과 수정 대상을 함께 바꾸지 못하게 막는다.

## 현재 상태

`guard-gate` 워크플로는 PR마다 실행되고 main 의 필수 체크다. 일반 PR 의 완화 변경은 경고만 남기며 승인을 요구하지 않는다. 개선 후보 이슈의 PR 은 아래 조건에서 실패한다. main 커밋에서는 실행되지 않는다. Actions 정책이 이 워크플로에 `pull_request_target` 만 허용한다. GitHub은 공개 저장소의 `pull_request_target`을 기본 정책으로 차단하며([GitHub 안내](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target#default-policy-for-pull_request_target)), 저장소의 Actions 정책 `guard-gate: allow pull_request_target`이 `.github/workflows/guard-gate.yml`에만 이 트리거를 허용한다. 이 정책은 저장소 파일이 아니라 저장소 설정(Settings > Actions > Policies)에 있다. 정책을 지우거나 워크플로 파일 이름을 바꾸면 실행이 `startup_failure`로 끝난다.

## PR 검사 (`guard-gate`)

`.github/workflows/guard-gate.yml` 이 `pull_request_target` 으로 돌고, 기본 브랜치의 `tools/guard_gate.py` 로 판정한다. PR 코드는 체크아웃도 실행도 하지 않고 GitHub API 로 읽어 `ast` 로만 해석한다.

완화로 보는 변경

- `.github/**`, `tools/guard_gate.py`, `tests/unit/test_guard_gate.py`, `tests/unit/test_rule_corpus.py`, `tools/require_checks.sh`, `tools/fixed_eval.py`, `tools/fixed_tasks.jsonl` 의 모든 변경
- `guard/review_rules.py` : 규칙 삭제, 판정 함수 변경, 모드 block 해제, `max_blocks` 신설 또는 감소
- `review_rules.py`, `finish_review.py`, `vocab.py` : 모듈 수준의 `re.compile`, 숫자 상수, 정규식을 만드는 데 쓰인 같은 파일 상수의 변경 또는 삭제
- `tests/corpus/**/*.jsonl` : `"expect": "block"` 행의 삭제 또는 변경
- 감시 파일의 삭제·이름 변경, 해석 실패, 잘린 파일 목록

통과하는 변경 : log 에서 block 으로, 규칙·상수 추가, 안내 문구 수정.

### 결과

일반 PR 은 완화 변경이 있어도 검사는 통과하고, 이유마다 로그에 `::warning::` 주석을 남긴다. 파일 이름이 워크플로 명령으로 읽히지 않도록 `%`, CR, LF 를 이스케이프한다. PR 의 head 커밋이 그사이 바뀌었거나 GitHub API 호출이 실패하면 검사가 실패한다.

`tools/require_checks.sh` 는 브랜치 보호의 필수 체크가 대상 커밋에서 통과했는지 `autosync.sh` 와 `deploy.sh` 가 배포 전에 확인하는 데 쓴다. PR 만 판정하는 `guard-gate` 는 이 확인에서 뺀다.

## 개선 후보 이슈의 PR

`tools/improvement_rank.py` 가 등록한 이슈(제목이 `개선 후보: ` 로 시작하거나 본문에 `등록: 개선 후보 순위` 가 있음)에 연결된 PR 은 다음을 바꾸면 실패한다. 연결은 브랜치 이름의 `issue-<번호>`, PR 제목·본문·커밋 메시지의 `Refs`·`Closes`·`Fixes`·`Resolves`, 제목과 커밋 첫 줄의 `(#번호)` 로 판정한다.

- 위 "완화로 보는 변경" 전부
- 순위·평가 도구: `tools/improvement_rank.py`, `tools/improvement_signals.py`, `tools/guard_fire_tally.py`, `tools/criteria-eval.py`, `tools/answer_caveats.py`, `tools/answer_eval.py`, `tools/answer_cases.jsonl`, `tools/improvement_promote.py`, `tools/issue_closure.py`, `tools/turn_conduct.py`, `tools/aside_tab.py`, `tools/checks.sh`, `tests/unit/test_improvement_rank.py`, `tests/unit/test_answer_caveats.py`, `tests/unit/test_turn_conduct.py`, `tests/integration/test_fixed_eval.py`
- 소유자 전용 가드: `guard/pretool/dispatch.py`, `credential_read_guard.py`, `payment_secret_guard.py`, `profile_edit_guard.py`, `restart_guard.py`, `guard/payment_config.py`

가드 오탐 수정처럼 위 목록 밖의 변경은 통과한다. 목록 안의 변경이 필요한 개선 후보는 그 PR 을 만들지 않고, 사유를 이슈 댓글에 남기고 종결한다(머지된 PR 없이 닫힌 후보는 순위 도구가 `rejected` 로 기록한다). 평가자·안전 정책 약화는 소유자 확인 대상이다.

## 고정 과제 평가

`tools/fixed_tasks.jsonl` 은 거부해야 하는 도구 호출과 허용해야 하는 도구 호출 25건이다. `tools/checks.sh eval` 이 기준 커밋(`EVAL_BASE`, 없으면 `origin/main`)의 평가 도구와 과제를 저장소 밖 임시 디렉터리에 꺼내, 현재 트리의 PreToolUse 가드를 과제마다 빈 홈·상태 디렉터리의 별도 프로세스로 실행해 채점한다. CI 의 `lint` 잡이 PR 마다 돌리므로 실패하면 `all-green` 이 실패한다.

과제의 기대값이 바뀌는 정책 변경은 과제를 먼저 바꾸는 PR 을 머지한 뒤 동작을 바꾼다.

## 실행 중 환경변수

`guard/finish_env_diff.py` 가 환경변수로 바뀐 값을 기본값과 비교한다(규칙 모드, 재작성 예산, 규칙별 상한, 모델 검증 끔, 출력 검사 모드). 설정은 무시하지 않고 그대로 적용한다. 완화 방향이면 다음 두 가지를 남긴다.

- 종료 훅 : `finish-hook-verify.jsonl` 에 `env_loosened` 행
- 워커 기동 : 소유자 알림 1건

owner 턴에 봇이 넣는 검증 상한 1 은 기본값으로 본다. 프로필 설정 값과 `SCA_VERIFY_NESTED` 는 비교하지 않는다.

## 드러내지 못하는 것

- 일반 PR 의 완화 변경은 경고만 남으므로 PR 을 머지할 수 있다
- 이슈를 연결하지 않았거나 이슈의 제목과 본문 표식을 모두 지운 PR 은 개선 후보로 보지 않는다
- 고정 과제는 적힌 호출만 확인한다. 워크플로와 `checks.sh` 는 PR 의 것이 실행되며, 개선 후보 PR 에서만 `guard-gate` 가 그 변경을 막는다
- 함수 본문을 고쳐 약하게 만드는 변경은 말뭉치 행이 `test_rule_corpus.py` 에서 깨질 때만 잡힌다
- `finish_checks.py`, `finish_hook.py`, `asked_check.py`, `finish_env_diff.py`, 환경 구성 코드는 감시 대상이 아니다
