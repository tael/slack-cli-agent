# SCA_* 환경변수 등록표

코드(`src/`, `tools/`, `scripts/`, `.github/`, `.beads/hooks/`)에 나오는 `SCA_` 토큰 전부를 적는다. `tests/unit/test_env_var_registry.py` 가 등록표와 코드를 양방향으로 대조한다: 코드에 있는데 여기 없거나, 여기 있는데 코드에 없거나, 읽는 위치 파일에 그 이름이 없으면 실패한다.

새 `SCA_` 이름을 추가하면 아래 표에 한 줄을 더한다. 이름 끝이 `_` 인 줄은 접두사다.

읽는 위치에는 엔진 환경 통과 목록(`src/slack_cli_agent/engine/environment.py`)도 들어간다. 봇이 정해 엔진 자식에게 넘기는 값은 그 목록과 읽는 훅이 한 쌍이다.

## 환경변수

| 이름 | 용도 | 읽는 위치 |
|---|---|---|
| `SCA_AGY_BINARY` | agy 실행 파일 경로. 없으면 /opt/homebrew/bin/agy | `src/slack_cli_agent/config/gemini_worker.py`, `src/slack_cli_agent/engine/environment.py` |
| `SCA_AGY_MAX_CHARS` | agy-run 출력 문자 수 상한 | `src/slack_cli_agent/engine/agy_run.py`, `src/slack_cli_agent/engine/environment.py` |
| `SCA_AGY_TIMEOUT_SEC` | agy-run 타임아웃 초 | `src/slack_cli_agent/engine/agy_run.py`, `src/slack_cli_agent/engine/environment.py` |
| `SCA_ATTACHED_IMAGES` | 현재 요청에 첨부된 이미지 경로 목록(JSON). main_direct_guard 가 메인의 Read 를 이 파일에만 허용한다. 첨부가 없으면 빈 값 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/pretool/main_direct_guard.py` |
| `SCA_MAIN_DIRECT` | 단일 루프 턴에서 메인이 직접 부를 수 있는 도구 목록. 그 턴 작업자가 가진 도구다. 없으면 메인은 작업자만 부른다 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/main_direct.py` |
| `SCA_ENGINE_RUN_AS` | 엔진 자식을 실행할 사용자 이름. 러너가 붙이고 실행 지점이 떼어 낸다. 엔진 자식에는 넘기지 않는다 | `src/slack_cli_agent/engine/isolation.py` |
| `SCA_GEMINI_SHADOW` | gemini shadow 판정(hit/miss). 트레이스 태그용 기록 전용 | `src/slack_cli_agent/assets/engine/hooks/langfuse_hook.py.asset`, `src/slack_cli_agent/core/pipeline_env.py`, `src/slack_cli_agent/engine/environment.py` |
| `SCA_STOP_OUTCOME_DIR` | 대화형 턴 디렉터리. Stop 훅(finish_hook)이 Stop 별 허용·차단 판정을 여기에 남긴다 | `src/slack_cli_agent/storage/stop_outcome.py` |
| `SCA_WORK_KIND` | gemini shadow 작업 분류. 트레이스 태그용 | `src/slack_cli_agent/assets/engine/hooks/langfuse_hook.py.asset`, `src/slack_cli_agent/core/pipeline_env.py`, `src/slack_cli_agent/engine/environment.py` |
| `SCA_GEMINI_WORKER` | gemini 작업자 활성화 플래그. 기본 꺼짐 | `src/slack_cli_agent/config/gemini_worker.py`, `src/slack_cli_agent/engine/environment.py` |
| `SCA_RESEARCH_GEMINI` | `0` 이면 lookup 의 Gemini 우선 조회 절을 끈다. 기본은 gemini 엔진 세팅이 있으면 켜짐 | `src/slack_cli_agent/config/research_routing.py` |
| `SCA_RESEARCH_GEMINI_MODEL` | lookup 의 Gemini 조회 모델. 비면 gemini 엔진 설정의 model | `src/slack_cli_agent/config/research_routing.py` |
| `SCA_AUDIT_LOG` | `tools/audit_e2e_table.py`·`tools/perf_phase0.py` 가 읽을 audit 기록 파일. `--log` 로도 준다. 둘 다 없으면 안내하고 끝난다 | `tools/audit_e2e_table.py`, `tools/perf_phase0.py` |
| `SCA_BOT_NAME` | 이슈 도구가 말하는 봇의 이름(상태 디렉터리 `~/.<이름>` 의 이름). 기본값이 없어 없으면 안내하고 끝난다. 이슈 매니저 데몬과 그 등록 스크립트는 쓰지 않는다 | `tools/owner_report.py`, `tools/manifest-audit.sh`, `tools/register-manifest-audit.sh` |
| `SCA_BLOCKED_LITERALS_FILE` | 커밋 차단할 비공개 문자열 목록 파일 경로. `git config hooks.blockedLiteralsFile` 대신 쓴다 | `tools/check_blocked_literals.py` |
| `SCA_BLOCK_SELFHEAL` | 차단 호출 자가 해소 알림. 0 이면 끈다 | `src/slack_cli_agent/observability/blocked_selfheal.py` |
| `SCA_BREW_PREFIX` | bin 에 링크되지 않은 Homebrew Python 을 찾을 접두 경로. 기본 /opt/homebrew | `tools/venv-python.sh` |
| `SCA_BUILD_COMMIT` | 빌드 커밋 SHA. 빌드 스탬프와 릴리스 스크립트·워크플로가 쓴다 | `.github/workflows/release.yml`, `src/slack_cli_agent/build_stamp.py`, `tools/build_release.sh` |
| `SCA_CLAIM_SESSION_ID` | 이슈를 맡고 해제하는 세션 값. 없으면 `CLAUDE_CODE_SESSION_ID` 앞 8자 | `tools/issue_claim.py` |
| `SCA_CLAUDE_ACCOUNT_PIN` | 계정 순환이 이 호출의 계정을 지정. 동시 턴이 공유하는 CLAUDE_ACCOUNT_FILE 보다 우선한다 | `src/slack_cli_agent/engine/environment.py` |
| `SCA_CLAUDE_ACCOUNT_STRICT` | 계정 순환이 켜진 턴에 세팅. 토큰 파일이 없으면 런처 토큰 대신 키체인 로그인을 쓴다 | `src/slack_cli_agent/engine/environment.py` |
| `SCA_CLAUDE_TOKEN_FILE` | `tools/interactive_turn_smoke.py` 가 읽을 토큰 파일. `--token-file` 로도 준다. 둘 다 없으면 안내하고 끝난다 | `tools/interactive_turn_smoke.py` |
| `SCA_CMD_FAIL_NOTIFY` | 명령 반복 실패 알림. 0 이면 끈다 | `src/slack_cli_agent/observability/command_fail_notify.py` |
| `SCA_FIGURATIVE_MIN_CHARS` | 비유 표현 판정을 하는 최소 글자 수 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/figurative.py` |
| `SCA_FIGURATIVE_MODE` | 채널별 비유 표현 판정 모드 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/figurative.py` |
| `SCA_FIGURATIVE_MODEL` | 비유 표현 판정 모델 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/figurative.py` |
| `SCA_FIGURATIVE_OUT` | 비유 표현 판정 결과를 남길 경로 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/figurative.py` |
| `SCA_FIGURATIVE_TIMEOUT` | 비유 표현 판정 제한 시간(초) | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/figurative.py` |
| `SCA_FINISH_KNOWLEDGE_FILE` | 이 턴에 로드한 지식 본문을 담은 임시 파일 경로. 종료 훅 검증이 읽는다 | `src/slack_cli_agent/engine/base.py`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/finish_review.py` |
| `SCA_FINISH_QUALITY_MODE` | block 이면 종료 훅의 품질 규칙이 다시 막는다. 없거나 다른 값이면 기록만 한다 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/finish_modes.py` |
| `SCA_FINISH_REWRITE_BUDGET` | 종료 훅이 한 턴에 허용하는 재작성 횟수 예산(0 이상 정수) | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/finish_review.py` |
| `SCA_FINISH_RULE_MODES` | 종료 훅 규칙별 모드 재지정(규칙=모드 쌍을 쉼표로 이음) | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/finish_modes.py` |
| `SCA_FINISH_VERIFY` | 종료 훅 모델 검증. 0/false/off/no 면 끈다(기본 켬) | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/finish_review.py` |
| `SCA_FINISH_VERIFY_MAX_BLOCKS` | 종료 훅 검증이 한 요청에서 막을 수 있는 최대 횟수 | `src/slack_cli_agent/core/pipeline_env.py`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/finish_review.py` |
| `SCA_FINISH_VERIFY_MODEL` | 종료 훅 모델 검증에 쓸 모델(기본 sonnet) | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/finish_review.py` |
| `SCA_GUARD_DENY_NOTIFY` | 가드 거부 알림. 0 이면 끈다 | `src/slack_cli_agent/observability/guard_deny_notify.py` |
| `SCA_GUARD_DENY_SUMMARY_AT` | 가드 거부 일일 요약 발송 시각(HH:MM, 기본 09:00 KST) | `src/slack_cli_agent/observability/guard_deny_notify.py` |
| `SCA_GH_REPO` | 이슈 도구가 보는 GitHub 저장소(`OWNER/NAME`). 비면 `tael/slack-cli-agent`. 연습 저장소로 돌릴 때만 쓴다 | `tools/owner_report.py`, `tools/register-issue-manager.sh` |
| `SCA_HOST_ALIAS` | 이슈를 맡는 장비의 별칭(`host:<별칭>` 라벨). 32자 이하 영문·숫자·`-`. `claim --lease` 에 필수. 공개 저장소이므로 실제 컴퓨터 이름을 쓰지 않는다. 이슈 매니저의 세션 값은 `im-<별칭>` | `tools/issue_claim.py`, `tools/issue_manager.py`, `tools/register-issue-manager.sh` |
| `SCA_HOOK_DELEGATED` | 훅이 이미 푸시·커밋하는 작업 트리의 훅으로 넘겼다는 표시. 있으면 다시 넘기지 않는다 | `.beads/hooks/commit-msg`, `.beads/hooks/pre-commit`, `.beads/hooks/pre-push` |
| `SCA_LANGFUSE_TRACE_ID` | 봇이 정한 턴 트레이스 ID(16진). Langfuse 훅과 단계 스팬이 턴 스팬에 쓴다 | `src/slack_cli_agent/assets/engine/hooks/langfuse_hook.NOTICE`, `src/slack_cli_agent/assets/engine/hooks/langfuse_hook.py.asset`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/observability/langfuse_stage_spans.py` |
| `SCA_MCP_` | 접두사. 프로필 MCP 서버의 비밀 환경값을 엔진 자식에게 옮길 때 붙이는 이름 | `src/slack_cli_agent/engine/claude_mcp_env.py`, `src/slack_cli_agent/engine/codex.py` |
| `SCA_PROFILE_EDIT_TURN` | 채널의 `profile_edit_bots` 에 적힌 봇의 위임 턴이면 TURN_ID 와 같은 값, 아니면 없음. 프로필 명령만 연다 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/pretool/profile_edit_guard.py`, `src/slack_cli_agent/reliability/restart.py` |
| `SCA_OWNER_TURN` | 소유자 턴이면 TURN_ID 와 같은 값, 아니면 없음 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/pretool/profile_edit_guard.py`, `src/slack_cli_agent/reliability/restart.py` |
| `SCA_PATCH_NOTES_MODEL` | 재기동 완료 알림 패치노트의 haiku 요약 사용 여부. 0/false/off/no 면 규칙 정제만 사용, 기본 켜짐 | `src/slack_cli_agent/reliability/patch_notes.py` |
| `SCA_PAYMENT_GUARD` | 결제 가드가 이름으로 보호할 대상(settings.payment_guard 의 JSON). 비면 이름으로 보호하는 규칙은 꺼지고 이름이 필요 없는 규칙만 남는다 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/payment_config.py` |
| `SCA_PENDING_LEDGER` | 턴 사이 미결 원장 연결. 0 이면 끈다 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/pending_ledger.py` |
| `SCA_PLAN_MODEL` | 단계 실패 뒤 재계획 모델 재지정(기본 haiku) | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/plan_steps.py` |
| `SCA_PLAN_SHORT_CALL` | 파이프라인이 이름 호출·인사뿐인 턴에 1, 짧은 불만·감탄·감사뿐인 턴에 feedback 으로 싣는다. 훅이 읽어 재조회 차단을 건너뛰고, feedback 이면 바로 답하라는 문구를 싣는다 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/short_call.py` |
| `SCA_STEERING_INBOX` | 실행 중 잡의 steering inbox 파일 경로. 있으면 PostToolUse 훅이 미소비 메시지를 additionalContext 로 내보낸다 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/steering.py`, `src/slack_cli_agent/guard/posttool/steering.py` |
| `SCA_META_TURN_MODE` | 직전 작업에 대한 논평뿐인 턴을 잡았을 때의 동작. shadow(기본, 기록만)\|warn(안내 추가)\|block(도구 없이 한 번 실행) | `src/slack_cli_agent/core/meta_turn.py` |
| `SCA_VAULT_WRITE_GUARD_MODE` | 저장 요청 없이 vault 서브에이전트를 부르는 호출의 판정 동작. shadow(기본, 기록만)\|warn(맥락 추가)\|block(거부) | `src/slack_cli_agent/guard/pretool/vault_write_guard.py` |
| `SCA_PROMPT_MANIFEST` | 세션의 프롬프트 매니페스트 경로. Langfuse 훅이 읽는다 | `src/slack_cli_agent/assets/engine/hooks/langfuse_hook.py.asset`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/engine/turn_files.py` |
| `SCA_PROMPT_SENT_SHA256` | 이 호출이 보낸 프롬프트의 sha256. Langfuse 훅이 읽는다 | `src/slack_cli_agent/assets/engine/hooks/langfuse_hook.py.asset`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/engine/turn_files.py` |
| `SCA_PUBLISH_RELEASE` | 저장소 변수. true 일 때만 릴리스 워크플로가 빌드 릴리스를 게시한다 | `.github/workflows/release.yml` |
| `SCA_PUSH_FULL` | 1 이면 푸시 전 게이트가 빠른 게이트 대신 전체 unit 스위트와 type 을 돌린다 | `tools/prepush-tests.sh` |
| `SCA_PYTEST_COVERAGE` | 0 이면 커버리지 없이 시험을 돌린다. 비면 Python 버전으로 정한다 | `.github/workflows/tests.yml`, `tools/checks.sh` |
| `SCA_CONCURRENT_RUNS` | 이 장비에서 동시에 처리하는 실행 수. 이슈 매니저는 이 값만큼 이슈를 동시에 맡고(기본 1) 각 실행에 같은 값을 넘긴다. `tools/pytest_workers.py` 가 1건 실행 때의 워커 수를 이 값으로 나눈다(실행당 최소 1). 비었거나 1 이상의 정수가 아니면 1. 데몬의 값은 `tools/register-issue-manager.sh` 에 줘서 서비스 파일에 남긴다 `SCA_PYTEST_WORKERS` 를 주면 그 값을 그대로 쓴다 | `tools/issue_manager.py`, `tools/pytest_workers.py`, `tools/prepush-tests.sh`, `tools/register-issue-manager.sh` |
| `SCA_PYTEST_WORKERS` | pytest 병렬 워커 수(-n 값). 비면 `tools/pytest_workers.py` 가 코어와 메모리(컨테이너 상한 포함)로 정한다(최대 12) | `.github/workflows/tests.yml`, `tools/checks.sh`, `tools/prepush-tests.sh` |
| `SCA_PYTHON` | 가상환경을 만들 인터프리터 경로. 비면 `.python-version` 판을 찾는다. 판이 다르면 거부한다 | `tools/venv-python.sh` |
| `SCA_REQUEST_RECEIVED_AT` | 봇이 요청 처리를 시작한 epoch 초. 감사 경과 시간과 트레이스 스팬 시작에 쓴다 | `src/slack_cli_agent/assets/engine/hooks/langfuse_hook.NOTICE`, `src/slack_cli_agent/assets/engine/hooks/langfuse_hook.py.asset`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/reliability/restart.py` |
| `SCA_UPLOAD_OUTBOX` | 토큰을 못 읽는 엔진이 올릴 파일을 두는 턴별 폴더. `engine_run_as` 가 켜진 봇의 요청 턴에만 있고, 봇이 답변과 함께 올린다 | `src/slack_cli_agent/assets/skills/slack-upload/SKILL.md`, `src/slack_cli_agent/assets/skills/slack-upload/scripts/slackupload.py`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/slack/upload_outbox.py` |
| `SCA_STATE_DIR` | 봇 상태 디렉터리. 엔진 환경에 넣어 가드 훅과 스킬 스크립트가 로그·원장 위치를 찾는다 | `scripts/deploy.sh`, `src/slack_cli_agent/core/pipeline_finish_review.py`, `src/slack_cli_agent/assets/skills/block-kit/SKILL.md`, `src/slack_cli_agent/assets/skills/block-kit/references/environment.md`, `src/slack_cli_agent/assets/skills/slack-read/SKILL.md`, `src/slack_cli_agent/assets/skills/slack-read/scripts/slackread.py`, `src/slack_cli_agent/assets/skills/slack-upload/SKILL.md`, `src/slack_cli_agent/assets/skills/slack-upload/scripts/slackupload.py`, `src/slack_cli_agent/engine/agy_run.py`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/finish_checks.py`, `src/slack_cli_agent/guard/hookkit.py`, `src/slack_cli_agent/guard/plan_steps.py`, `src/slack_cli_agent/guard/posttool/output_cap.py`, `src/slack_cli_agent/guard/posttool/parallel_nudge.py`, `src/slack_cli_agent/guard/pretool/browser_route_guard.py`, `src/slack_cli_agent/guard/pretool/credential_read_guard.py`, `src/slack_cli_agent/guard/review_rules.py`, `src/slack_cli_agent/guard/step_bash.py`, `tools/fixed_eval.py`, `tools/fixed_tasks.jsonl` |
| `SCA_TEST_TIME_FACTOR` | slow 표시 없는 시험의 1초 예산에 곱하는 하한 배수. 비면 1, 기계 부하(load/CPU 수)가 더 크면 그 값을 쓴다 | `.github/workflows/tests.yml`, `tools/prepush-tests.sh` |
| `SCA_TURN_ID_ALIASES` | 턴 ID 를 추가로 내보낼 이름들(쉼표 구분). 봇 프로세스 환경에서만 읽고 자식에게는 넘기지 않는다 | `src/slack_cli_agent/engine/environment.py` |
| `SCA_VERIFY_NESTED` | 중첩 검증 claude 안에서 세팅해 그 실행이 다시 검증하지 않게 한다 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/finish_review.py`, `src/slack_cli_agent/guard/pending_ledger.py`, `src/slack_cli_agent/guard/plan_steps.py`, `src/slack_cli_agent/guard/pretool/agent_cap.py`, `src/slack_cli_agent/guard/pretool/main_direct_guard.py`, `src/slack_cli_agent/guard/pretool/worker_wait_cap.py`, `tools/criteria-eval.py` |

## 환경변수가 아닌 SCA_ 토큰

| 이름 | 용도 | 나오는 위치 |
|---|---|---|
| `SCA_CMD_EOF` | 환경변수 아님. 감시 스크립트 heredoc 종결 태그 | `src/slack_cli_agent/assets/prompts/watch_background_note.md`, `src/slack_cli_agent/reliability/watchresult.py` |
| `SCA_WATCH_EXIT__` | 환경변수 아님. 감시 스크립트가 출력 끝에 찍는 종료 코드 마커(__SCA_WATCH_EXIT__=<코드>) | `src/slack_cli_agent/assets/prompts/watch_background_note.md`, `src/slack_cli_agent/reliability/watchresult.py` |
| `SCA_RELEASE_REPO` | 릴리스를 받을 GitHub 저장소(owner/name). 없으면 tael/slack-cli-agent | `src/slack_cli_agent/release_install.py` |
| `SCA_TCC_EXEMPT_PATHS` | TCC 대화상자가 뜨지 않는 경로 목록(os.pathsep 구분). 스캔 가드가 이 아래는 통과시킨다. 프로필 settings.tcc_exempt_paths 에서 턴마다 채운다 | `src/slack_cli_agent/config/settings.py`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/pretool/scan_guard.py` |
