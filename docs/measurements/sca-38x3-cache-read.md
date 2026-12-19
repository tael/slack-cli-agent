# sca-38x3 캐시 읽기(cache_read_input_tokens) 측정

## 적용 전 기준선

- 원천: ~/.claude/projects/-Users-Shared-shinji-work/*/subagents/agent-*.jsonl
- 기간: KST 2026-12-17 ~ 2026-12-20
- 세션 1,049개, 세션당 cache_read 중앙값 61,687
- 호출 5,034건, 호출당 cache_read 중앙값 22,711

| 유형 | 세션당 중앙값 | n | 적용 후(배포 후 3일) |
|---|---|---|---|
| handoff | 67,144 | 351 | 미측정 |
| lookup | 53,453 | 234 | 미측정 |
| analyst | 28,165.5 | 132 | 미측정 |
| probe | 210,318 | 89 | 미측정 |
| planner | 0 | 68 | 미측정 |
| coder | 209,751 | 53 | 미측정 |
| slack | 155,094 | 36 | 미측정 |
| vault | 123,778 | 29 | 미측정 |
| advisor | 46,640 | 20 | 미측정 |
| verifier | 39,739 | 19 | 미측정 |
| executor | 167,679 | 12 | 미측정 |

## 적용 후 측정

배포 후 3일 구간으로 아래를 돌려 같은 표에 추가한다(현재 미측정).

    uv run python tools/measure_worker_cache_read.py --projects-dir <프로젝트 로그 디렉터리> <시작> <종료>
