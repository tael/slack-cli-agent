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
| `SCA_MAIN_DIRECT` | 단일 루프 턴에서 메인이 직접 조회할 수 있는 도구 목록. 그 턴 작업자가 가진 도구다. 없으면 메인은 작업자만 부른다 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/main_direct.py` |
| `SCA_ENGINE_RUN_AS` | 엔진 자식을 실행할 사용자 이름. 러너가 붙이고 실행 지점이 떼어 낸다. 엔진 자식에는 넘기지 않는다 | `src/slack_cli_agent/engine/isolation.py` |
| `SCA_GEMINI_SHADOW` | gemini shadow 판정(hit/miss). 트레이스 태그용 기록 전용 | `src/slack_cli_agent/assets/engine/hooks/langfuse_hook.py.asset`, `src/slack_cli_agent/core/pipeline_env.py`, `src/slack_cli_agent/engine/environment.py` |
| `SCA_STOP_OUTCOME_DIR` | 대화형 턴 디렉터리. Stop 훅(finish_hook)이 Stop 별 허용·차단 판정을 여기에 남긴다 | `src/slack_cli_agent/storage/stop_outcome.py` |
| `SCA_WORK_KIND` | gemini shadow 작업 분류. 트레이스 태그용 | `src/slack_cli_agent/assets/engine/hooks/langfuse_hook.py.asset`, `src/slack_cli_agent/core/pipeline_env.py`, `src/slack_cli_agent/engine/environment.py` |
| `SCA_GEMINI_WORKER` | gemini 작업자 활성화 플래그. 기본 꺼짐 | `src/slack_cli_agent/config/gemini_worker.py`, `src/slack_cli_agent/engine/environment.py` |
| `SCA_RESEARCH_GEMINI` | `0` 이면 lookup 의 Gemini 우선 조회 절을 끈다. 기본은 gemini 엔진 세팅이 있으면 켜짐 | `src/slack_cli_agent/config/research_routing.py` |
| `SCA_RESEARCH_GEMINI_MODEL` | lookup 의 Gemini 조회 모델. 비면 gemini 엔진 설정의 model | `src/slack_cli_agent/config/research_routing.py` |
| `SCA_BLOCKED_LITERALS_FILE` | 커밋 차단할 비공개 문자열 목록 파일 경로. `git config hooks.blockedLiteralsFile` 대신 쓴다 | `tools/check_blocked_literals.py` |
| `SCA_BLOCK_SELFHEAL` | 차단 호출 자가 해소 알림. 0 이면 끈다 | `src/slack_cli_agent/observability/blocked_selfheal.py` |
| `SCA_BREW_PREFIX` | bin 에 링크되지 않은 Homebrew Python 을 찾을 접두 경로. 기본 /opt/homebrew | `tools/venv-python.sh` |
| `SCA_BUILD_COMMIT` | 빌드 커밋 SHA. 빌드 스탬프와 릴리스 스크립트·워크플로가 쓴다 | `.github/workflows/release.yml`, `src/slack_cli_agent/build_stamp.py`, `tools/build_release.sh` |
| `SCA_CLAUDE_ACCOUNT_PIN` | 계정 순환이 이 호출의 계정을 지정. 동시 턴이 공유하는 CLAUDE_ACCOUNT_FILE 보다 우선한다 | `src/slack_cli_agent/engine/environment.py` |
| `SCA_CLAUDE_ACCOUNT_STRICT` | 계정 순환이 켜진 턴에 세팅. 토큰 파일이 없으면 런처 토큰 대신 키체인 로그인을 쓴다 | `src/slack_cli_agent/engine/environment.py` |
| `SCA_CMD_FAIL_NOTIFY` | 명령 반복 실패 알림. 0 이면 끈다 | `src/slack_cli_agent/observability/command_fail_notify.py` |
| `SCA_DELEGATION_GUARD` | 위임 가드. 0 이면 이 봇만 끈다 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/pretool/delegation_guard.py` |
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
| `SCA_HOOK_DELEGATED` | 훅이 이미 푸시·커밋하는 작업 트리의 훅으로 넘겼다는 표시. 있으면 다시 넘기지 않는다 | `.beads/hooks/commit-msg`, `.beads/hooks/pre-commit`, `.beads/hooks/pre-push` |
| `SCA_LANGFUSE_TRACE_ID` | 봇이 정한 턴 트레이스 ID(16진). Langfuse 훅과 단계 스팬이 턴 스팬에 쓴다 | `src/slack_cli_agent/assets/engine/hooks/langfuse_hook.NOTICE`, `src/slack_cli_agent/assets/engine/hooks/langfuse_hook.py.asset`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/observability/langfuse_stage_spans.py` |
| `SCA_MCP_` | 접두사. 프로필 MCP 서버의 비밀 환경값을 엔진 자식에게 옮길 때 붙이는 이름 | `src/slack_cli_agent/engine/claude_mcp_env.py`, `src/slack_cli_agent/engine/codex.py` |
| `SCA_OWNER_TURN` | 소유자 턴이면 TURN_ID 와 같은 값, 아니면 없음 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/pretool/profile_edit_guard.py`, `src/slack_cli_agent/reliability/restart.py` |
| `SCA_PATCH_NOTES_MODEL` | 재기동 완료 알림 패치노트의 haiku 요약 사용 여부. 0/false/off/no 면 규칙 정제만 사용, 기본 켜짐 | `src/slack_cli_agent/reliability/patch_notes.py` |
| `SCA_PAYMENT_GUARD` | 결제 가드가 이름으로 보호할 대상(settings.payment_guard 의 JSON). 비면 이름으로 보호하는 규칙은 꺼지고 이름이 필요 없는 규칙만 남는다 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/payment_config.py` |
| `SCA_CLAUDE_SDK` | 1 이면 보조 claude 호출을 SDK 세션으로 실행한다. 프로필 `sdk` 옵션을 따라 기동 때 정해진다 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/claude_call.py` |
| `SCA_PENDING_LEDGER` | 턴 사이 미결 원장 연결. 0 이면 끈다 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/pending_ledger.py` |
| `SCA_PLAN_CHECK_MAX_BLOCKS` | 플랜 확인으로 종료 훅이 막을 수 있는 최대 횟수 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/finish_review.py` |
| `SCA_PLAN_EFFORT` | 플래너 호출의 `--effort`. 없으면 CLI 기본값 | `src/slack_cli_agent/config/settings.py`, `src/slack_cli_agent/core/pipeline_deps.py`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/plan_agent.py` |
| `SCA_PLAN_FORCE_PARALLEL` | 비어 있지 않고 0 이 아니면 병렬 갈래를 강제한다 | `src/slack_cli_agent/guard/pretool/plan_gate.py` |
| `SCA_PLAN_INTAKE` | 1 이면 플래너가 의도·가정·확인 항목까지 쓴다 | `src/slack_cli_agent/config/settings.py`, `src/slack_cli_agent/core/pipeline_deps.py`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/plan_start.py`, `src/slack_cli_agent/guard/pretool/plan_gate.py` |
| `SCA_PLAN_INTAKE_CHECK` | 1 이면 종료 훅이 플랜의 확인 항목을 결과와 대조한다 | `src/slack_cli_agent/config/settings.py`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/finish_review.py` |
| `SCA_PLAN_INTAKE_INJECT` | 1 이면 플랜 주입에 기대 결과·가정·확인 항목을 넣는다 | `src/slack_cli_agent/config/settings.py`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/pretool/plan_gate.py` |
| `SCA_PLAN_INTAKE_SCHEMA` | 2 이면 플래너가 inputs/output 형식으로 쓴다 | `src/slack_cli_agent/config/settings.py`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/plan_start.py` |
| `SCA_PLAN_NOWAIT` | 1 이면 미리 시작한 플래너가 진행 중이어도 작업자 호출이 기다리지 않는다(settings.plan_prestart_wait 가 false) | `src/slack_cli_agent/config/settings.py`, `src/slack_cli_agent/core/pipeline_deps.py`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/plan_agent.py`, `src/slack_cli_agent/guard/plan_prestart.py`, `src/slack_cli_agent/guard/posttool/plan_agent_result.py` |
| `SCA_PLAN_MODEL` | 플래너 모델 재지정(기본 haiku) | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/plan_start.py` |
| `SCA_PLAN_OUTPUT_CHECK` | 종료 훅이 v2 플랜의 기대 출력을 답과 대조. record 또는 block | `src/slack_cli_agent/config/settings.py`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/finish_review.py` |
| `SCA_TURN_GUIDANCE` | 이번 턴 요청이 고른 when: 지침의 이름과 답 형식(JSON). 계획 입력과 종료 훅 판정이 읽음 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/plan_agent.py`, `src/slack_cli_agent/guard/pretool/plan_gate.py` |
| `SCA_PLAN_PRESTART` | 봇이 미리 쓴 플래너 결과 파일 경로. 없으면 기능이 꺼진 것 | `src/slack_cli_agent/config/settings.py`, `src/slack_cli_agent/core/plan_prestart.py`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/plan_agent.py`, `src/slack_cli_agent/guard/plan_prestart.py` |
| `SCA_PLAN_REFINE` | combined 면 플래너가 계획 전에 요청을 다듬는다 | `src/slack_cli_agent/config/settings.py`, `src/slack_cli_agent/core/pipeline_deps.py`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/plan_start.py` |
| `SCA_PLAN_SHORT_CALL` | 파이프라인이 이름 호출·인사뿐인 턴에 1, 짧은 불만·감탄·감사뿐인 턴에 feedback 으로 싣는다. 훅이 읽어 planner 와 재조회 차단을 건너뛰고, feedback 이면 바로 답하라는 문구를 싣는다 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/plan_short.py` |
| `SCA_PLAN_SKILLS` | 단계가 지명할 수 있는 스킬 이름·설명 JSON | `src/slack_cli_agent/config/settings.py`, `src/slack_cli_agent/core/pipeline_deps.py`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/plan_start.py`, `src/slack_cli_agent/guard/plan_steps.py`, `src/slack_cli_agent/guard/pretool/plan_gate.py` |
| `SCA_PLAN_SKILL_NAMES` | 봇의 스킬 이름. 스킬 갈래를 실행하는 워커로 보내는 데 쓴다 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/pretool/plan_gate.py` |
| `SCA_PLAN_SOURCES` | 이 턴이 가진 도구 이름 JSON 목록. 플래너가 쓴다 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/plan_start.py` |
| `SCA_STEERING_INBOX` | 실행 중 잡의 steering inbox 파일 경로. 있으면 PostToolUse 훅이 미소비 메시지를 additionalContext 로 내보낸다 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/steering.py`, `src/slack_cli_agent/guard/posttool/steering.py` |
| `SCA_PLAN_STEPS` | 1 이면 플래너가 순서가 있는 단계를 쓴다 | `src/slack_cli_agent/config/settings.py`, `src/slack_cli_agent/core/pipeline_deps.py`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/plan_start.py`, `src/slack_cli_agent/guard/plan_steps.py` |
| `SCA_PLAN_WORKFLOWS` | 플래너가 요청을 분류할 워크플로 ID 와 설명 JSON | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/plan_start.py` |
| `SCA_META_TURN_MODE` | 직전 작업에 대한 논평뿐인 턴을 잡았을 때의 동작. shadow(기본, 기록만)\|warn(안내 추가)\|block(도구 없이 한 번 실행) | `src/slack_cli_agent/core/meta_turn.py` |
| `SCA_VAULT_WRITE_GUARD_MODE` | 저장 요청 없이 vault 서브에이전트를 부르는 호출의 판정 동작. shadow(기본, 기록만)\|warn(맥락 추가)\|block(거부) | `src/slack_cli_agent/guard/pretool/vault_write_guard.py` |
| `SCA_PROMPT_MANIFEST` | 세션의 프롬프트 매니페스트 경로. Langfuse 훅이 읽는다 | `src/slack_cli_agent/assets/engine/hooks/langfuse_hook.py.asset`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/engine/turn_files.py` |
| `SCA_PROMPT_SENT_SHA256` | 이 호출이 보낸 프롬프트의 sha256. Langfuse 훅이 읽는다 | `src/slack_cli_agent/assets/engine/hooks/langfuse_hook.py.asset`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/engine/turn_files.py` |
| `SCA_PUBLISH_RELEASE` | 저장소 변수. true 일 때만 릴리스 워크플로가 빌드 릴리스를 게시한다 | `.github/workflows/release.yml` |
| `SCA_PUSH_FULL` | 1 이면 푸시 전 게이트가 빠른 게이트 대신 전체 unit 스위트와 type 을 돌린다 | `tools/prepush-tests.sh` |
| `SCA_PYTEST_COVERAGE` | 0 이면 커버리지 없이 시험을 돌린다. 비면 Python 버전으로 정한다 | `.github/workflows/tests.yml`, `tools/checks.sh` |
| `SCA_PYTEST_WORKERS` | pytest 병렬 워커 수(-n 값). 비면 checks.sh 가 기본을 쓴다 | `.github/workflows/tests.yml`, `tools/checks.sh`, `tools/prepush-tests.sh` |
| `SCA_PYTHON` | 가상환경을 만들 인터프리터 경로. 비면 `.python-version` 판을 찾는다. 판이 다르면 거부한다 | `tools/venv-python.sh` |
| `SCA_REQUEST_RECEIVED_AT` | 봇이 요청 처리를 시작한 epoch 초. 감사 경과 시간과 트레이스 스팬 시작에 쓴다 | `src/slack_cli_agent/assets/engine/hooks/langfuse_hook.NOTICE`, `src/slack_cli_agent/assets/engine/hooks/langfuse_hook.py.asset`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/reliability/restart.py` |
| `SCA_STATE_DIR` | 봇 상태 디렉터리. 엔진 환경에 넣어 가드 훅과 스킬 스크립트가 로그·원장 위치를 찾는다 | `scripts/deploy.sh`, `src/slack_cli_agent/assets/skills/block-kit/SKILL.md`, `src/slack_cli_agent/assets/skills/block-kit/references/environment.md`, `src/slack_cli_agent/assets/skills/slack-read/SKILL.md`, `src/slack_cli_agent/assets/skills/slack-read/scripts/slackread.py`, `src/slack_cli_agent/assets/skills/slack-upload/SKILL.md`, `src/slack_cli_agent/assets/skills/slack-upload/scripts/slackupload.py`, `src/slack_cli_agent/engine/agy_run.py`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/finish_checks.py`, `src/slack_cli_agent/guard/hookkit.py`, `src/slack_cli_agent/guard/plan_steps.py`, `src/slack_cli_agent/guard/posttool/output_cap.py`, `src/slack_cli_agent/guard/posttool/parallel_nudge.py`, `src/slack_cli_agent/guard/pretool/browser_route_guard.py`, `src/slack_cli_agent/guard/pretool/credential_read_guard.py`, `src/slack_cli_agent/reliability/channel_join.py` |
| `SCA_TEST_TIME_FACTOR` | slow 표시 없는 시험의 1초 예산에 곱하는 하한 배수. 비면 1, 기계 부하(load/CPU 수)가 더 크면 그 값을 쓴다 | `.github/workflows/tests.yml`, `tools/prepush-tests.sh` |
| `SCA_TURN_ID_ALIASES` | 턴 ID 를 추가로 내보낼 이름들(쉼표 구분). 봇 프로세스 환경에서만 읽고 자식에게는 넘기지 않는다 | `src/slack_cli_agent/engine/environment.py` |
| `SCA_VERIFY_NESTED` | 중첩 검증 claude 안에서 세팅해 그 실행이 다시 검증하지 않게 한다 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/finish_review.py`, `src/slack_cli_agent/guard/pending_ledger.py`, `src/slack_cli_agent/guard/plan_start.py`, `src/slack_cli_agent/guard/plan_steps.py`, `src/slack_cli_agent/guard/pretool/agent_cap.py`, `src/slack_cli_agent/guard/pretool/lite_counter.py`, `src/slack_cli_agent/guard/pretool/main_direct_guard.py`, `src/slack_cli_agent/guard/pretool/worker_wait_cap.py`, `tools/criteria-eval.py` |

## 환경변수가 아닌 SCA_ 토큰

| 이름 | 용도 | 나오는 위치 |
|---|---|---|
| `SCA_CMD_EOF` | 환경변수 아님. 감시 스크립트 heredoc 종결 태그 | `src/slack_cli_agent/assets/prompts/watch_background_note.md`, `src/slack_cli_agent/reliability/watchresult.py` |
| `SCA_WATCH_EXIT__` | 환경변수 아님. 감시 스크립트가 출력 끝에 찍는 종료 코드 마커(__SCA_WATCH_EXIT__=<코드>) | `src/slack_cli_agent/assets/prompts/watch_background_note.md`, `src/slack_cli_agent/reliability/watchresult.py` |
| `SCA_LITE_CHANGE_OPEN` | 기본 미설정=꺼짐. `1` 이면 단건 설정 변경 경량 경로 개방(소유자 턴만, 메인이 대상 파일 직접 수정) | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/lite_change.py` |
| `SCA_LITE_CHANGE_TARGETS` | 단건 설정 변경 허용 파일 JSON(id 별 경로와 로더 파싱용 python) | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/lite_change.py` |
| `SCA_LITE_OPEN` | 기본 미설정=꺼짐. `1` 이면 lite Fast Path 개방(planner 생략, 도구 2회까지 직접 조회) | `src/slack_cli_agent/config/settings.py`, `src/slack_cli_agent/core/pipeline_deps.py`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/lite.py` |
| `SCA_LITE_STATE_DIR` | Shadow 기록과 도구 카운터 상태 디렉터리 | `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/lite.py` |
| `SCA_RELEASE_REPO` | 릴리스를 받을 GitHub 저장소(owner/name). 없으면 tael/slack-cli-agent | `src/slack_cli_agent/release_install.py` |
| `SCA_TCC_EXEMPT_PATHS` | TCC 대화상자가 뜨지 않는 경로 목록(os.pathsep 구분). 스캔 가드가 이 아래는 통과시킨다. 프로필 settings.tcc_exempt_paths 에서 턴마다 채운다 | `src/slack_cli_agent/config/settings.py`, `src/slack_cli_agent/engine/environment.py`, `src/slack_cli_agent/guard/pretool/scan_guard.py` |
