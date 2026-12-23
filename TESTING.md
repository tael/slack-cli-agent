# 테스트 작성·유지보수 표준

테스트를 쓸지, 남길지, 지울지의 판단 기준이다. 시험 실행 규칙은 [tests/AGENTS.md](tests/AGENTS.md), 검사 규칙 표는 [docs/coding-rules.md](docs/coding-rules.md) 에 있다.

## 기준

깨져야 할 때만 깨지는 테스트를 쓴다. 테스트 개수는 목표로 삼지 않는다.

## 기존 규칙과의 관계

- 새 동작에 실패하는 시험을 먼저 만드는 규칙([tests/AGENTS.md](tests/AGENTS.md), TEST-5)은 유지한다. 이 문서는 그 개수를 happy path 와 실패 경계값 1~2개로 정한다
- 커버리지 하한(TEST-3)도 유지한다. 테스트를 삭제할 때에도 하한 미만으로 내려가지 않게 한다

## 작성 4원칙

### Behavior > Implementation

private state 나 내부 호출 순서를 보지 않는다. 외부에서 관찰 가능한 contract 와 behavior 만 검증한다.

### Risk-based Priority

아래는 테스트가 필수다.

- 보안·가드
- 데이터 유실
- 결제·외부 발신
- 실제로 발생한 회귀 버그

단순 포맷터, 상수, 문구 수정에는 테스트를 추가하지 않는다. 새 동작을 더하는 변경은 TEST-5 를, 커버리지 하한은 TEST-3 을 따른다.

### No Mock-the-world

- mock 이 대상 로직보다 큰 테스트를 쓰지 않는다
- 가짜 `gh`·Slack 응답을 그대로 확인하는 것에 그치는 테스트를 쓰지 않는다
- contract test 와 thin integration test 를 우선한다

### Unit 과 Eval 분리

- 결정론적 코드(guard, parser, router)는 unit·integration 테스트로 검증한다
- LLM 판단(응답 품질, 도구 선택, give-up 판정)은 Golden Eval dataset 으로 검증한다. unit 테스트에서 LLM 출력 문구를 정규식으로 assert 하지 않는다
- guard 가 입력을 정규식으로 판정하는 로직의 입출력 검증은 결정론적 코드의 검증이므로 위 금지 대상이 아니다

## PR 게이트

- 버그 수정: 버그를 재현하는 실패 테스트 1개를 먼저 만들고(Red), 그 뒤 수정해 통과시킨다(Green). 필수다
- 새 기능: 핵심 happy path 와 실패 경계값 1~2개를 검증한다

금지:

- 1줄 문구·상수 변경에 테스트 추가
- 개수를 늘리기 위한 중복 parametrize
- flaky 테스트를 skip 으로 방치

## 삭제 기준

- 3개월 이상 실제 버그를 잡지 못했고 리팩터링마다 깨지는 테스트는 제거한다
- 보안·가드 회귀 테스트는 검출 이력이 없다는 이유만으로 지우지 않는다

## 시간 예산

목표값이다.

| 대상 | 목표 |
|---|---|
| unit | 60초 이하 |
| pre-push | 10초 이하 |

## 실행 방법

가상환경은 `uv sync --extra dev` 로 만든다. 맨 `python3` 로 시험을 돌리지 않는다.

```bash
# 빠른 실행: slow, real_cli 제외, 커버리지 없음
tools/checks.sh test-fast tests/unit

# CI 와 같은 범위
tools/checks.sh test

# pytest 직접 실행
uv run --no-sync python -m pytest tests

# 푸시 전 게이트 (pre-push 훅이 부른다)
tools/prepush-tests.sh

# 푸시 전 게이트에서 unit 전체
SCA_PUSH_FULL=1 git push
```

`tests/real_cli` 는 실제 엔진 CLI 를 부르므로 기본 실행에서 빠진다. 시험마다의 시간 상한은 [docs/test-time-cap.md](docs/test-time-cap.md) 를 본다.

## 레퍼런스

- Google Testing Blog, [Test Behavior, Not Implementation](https://testing.googleblog.com/2013/08/testing-on-toilet-test-behavior-not.html)
- Google Testing Blog, [Just Say No to More End-to-End Tests](https://testing.googleblog.com/2015/04/just-say-no-to-more-end-to-end-tests.html)
- Kent C. Dodds, [Write tests. Not too many. Mostly integration.](https://kentcdodds.com/blog/write-tests)
- Anthropic, [Demystifying evals for AI agents](https://www.anthropic.com/engineering/demystifying-evals-for-ai-agents)
