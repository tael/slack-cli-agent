# tests 규칙

시험 작성·실행 규칙이다. 규칙 표와 장치 경로는 [docs/coding-rules.md](/docs/coding-rules.md) 에 있다.

- 새 동작은 실패하는 시험을 먼저 만들고 실제로 실패하는 것을 확인한 뒤 구현한다. 구현 뒤 판정을 되돌려 시험이 실패하는지 다시 잰다
- 시험 `uv run --no-sync python -m pytest tests`. `-n 12` 는 pyproject addopts 에 있다. CI 는 `tests/real_cli` 를 뺀 전부(`tests/unit`, `tests/engine`, `tests/integration`, `tests/shadow`, `tests/test_handoff_claim.py`)를 돈다. 워커 수는 러너 코어 수(`SCA_PYTEST_WORKERS=auto`), 커버리지는 3.15.3 잡에서만 잰다 — 3.11 은 커버리지 트레이스 훅 설치 경합으로 스레드가 시작 시 죽는다(CPython gh-98257). 이 범위는 엔진 CLI, 로그인, 요금 없이 돈다
- 시험 안에서 pytest 를 다시 띄우지 않는다. CI 러너는 코어가 적고 바깥 suite 가 `-n 12` 로 돌아, 안쪽 pytest 가 느려지면 바깥 시험의 `--timeout` 이 먼저 터지고 자식이 안 죽어 job 15분을 그대로 쓴다. 외부 명령을 띄우는 시험은 `subprocess` 에 `timeout` 을 붙여 자식이 먼저 죽게 둔다
