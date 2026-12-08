# 시험 상한

`pyproject.toml` 의 `addopts` 가 `--timeout=120 --timeout-method=signal` 로
시험마다 상한을 둔다. 이 문서는 그 값을 고른 근거와 가드가 덮는 범위를 적는다.

## 왜 두는가

- CI 의 `unit (3.11)` 이 상한 없는 대기로 멈춰 `timeout-minutes: 15` 를 다 쓰고
  취소된 적이 있다
- `faulthandler_timeout=180` 은 traceback 만 출력하고 프로세스를 끝내지 않는다.
  그래서 멈춘 시험의 스택은 남았지만 job 은 제한까지 돌았다
- 취소된 job 은 `gh run view --job <id> --log-failed` 가 빈 출력을 낸다. 어느
  시험이 멈췄는지 이름으로 드러나지 않는다
- 상한은 이것을 시험 이름이 붙은 실패로 바꾼다. 그게 이 가드의 목적이다

## 무엇을 덮는가

상한은 무엇이 막았는지와 무관하게 발동한다. 금지 구문 목록을 관리하지 않아도
아래가 모두 같은 결과를 낸다.

- 인자 없는 `thread.join()`
- `Event.wait()`, `queue.get()`, `lock.acquire()`, `subprocess.wait()` 의 상한 없는 호출
- 조건이 안 풀리는 polling 반복

## 왜 120초인가

CI 범위 전체(`tests/unit`, `tests/engine`, `tests/integration`, `tests/shadow`,
`tests/test_handoff_claim.py`)를 Python 3.11 에서 재어 정했다.

| 항목 | 값 |
|---|---|
| 가장 느린 정상 시험 | 25.2초 (`test_plan_flow.py::TestPlanGateInject::test_계획이_없거나_진행_중이면_아무것도_하지_않는다`) |
| 그다음 | 5.3초 |
| 전체 소요 | 36.4초 |

가장 느린 시험의 4.8배를 상한으로 둔다. CI 러너는 로컬보다 느리므로 그 여유를
남긴다. 25초짜리 하나만 상한 근처이고 나머지는 한 자리 초다.

## 발동·미발동 확인

도입 시점에 하위 프로세스 pytest 로 한 번 확인했다. 상한 없는 `join` 과 상한
없는 polling 을 쓴 시험을 넣고 `--timeout=20` 으로 돌린 결과다.

- 발동: 두 시험이 각자 이름 붙은 `Timeout` 실패로 끝나고 전체는 23.5초에 완주
- 미발동: 같은 파일의 정상 시험은 통과
- 상한이 없으면 같은 실행이 끝나지 않는다. 30초에 스택 덤프, 100초에 강제 종료

이 확인은 pytest-timeout 의 동작을 본 것이라 시험으로 남기지 않았다. 저장소가
깨뜨릴 수 있는 것은 설정이므로 `tests/unit/test_timeout_setting.py` 가 상한이
실행에 걸려 있는지만 단정한다. addopts 에서 `--timeout` 을 지우면 실패한다.

## 운영 코드는 고치지 않는다

`core/worker.py` 의 `run_forever` 는 루프를 끝내기 전 띄운 스레드를 상한 없이
join 한다. 중간에 끊으면 처리 중이던 건이 처리 표식만 남고 아무도 끝내지 않으므로
상한을 두면 안 된다. 재기동을 요청한 턴만 유예를 받는다. 막을 대상은 그 join 을
부르는 시험이다.
