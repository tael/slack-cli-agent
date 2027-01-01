# 엔진 settings — 무엇을 어디에 두면 무엇이 막히는가

claude 엔진에 걸리는 `permissions` 는 운영물이라 저장소에 없다. 그래서 봇 3개가
전부 그 파일 없이 돌았고 `deny` 가 하나도 안 걸린 채였다(sca-j2zp). 이 문서는
어떤 파일이 어느 요청에 걸리는지, 본보기를 어떻게 까는지를 적는다.

## 파일 자리와 적용 범위

상태 디렉터리의 `engine/` 아래에 둔다. 이름은 `StatePaths.engine_settings` 가
정한다(`settings-<엔진>.json`, 수준별은 `settings-<엔진>.<수준>.json`).

| 파일 | 걸리는 요청 |
|---|---|
| `engine/settings-claude.json` | 모든 요청. 공통 바탕이다 |
| `engine/settings-claude.owner.json` | 소유자 요청에만 덧씌운다 |
| `engine/settings-claude.trusted.json` | 채널 신뢰 사용자 요청에만 덧씌운다 |
| `engine/settings-claude.general.json` | 그 밖의 모든 사용자 요청에 덧씌운다 |

엔진은 `공통 + 수준별 덧씌움 + 요청별 진행 훅` 을 한 JSON 으로 합쳐
`--settings` 하나로 넘긴다(`engine/claude.py` 의 `_settings_value`). 합치는
규칙은 `engine/claude_settings.py` 에 있다 — 사전은 키로, 목록은 이어 붙이고
중복을 거른다. 그래서 덧씌움은 공통의 `deny` 를 지우지 못하고 더하기만 한다.

원본 `bot.py` 는 수준마다 파일 하나를 통째로 뒀지만 여기는 덧씌움이다. 원본은
owner 와 trusted 파일이 같은 항목을 들고 있어 손으로 맞춰야 했다.

## 무엇을 어디 두면 무엇이 막히는가

- **공통 파일에 `Bash` 를 넣으면 소유자도 Bash 를 못 쓴다.** 공통은 모든 수준에
  걸리고 덧씌움이 그것을 되돌리지 못한다. 도구 전면 차단은 general 에만 둔다
- **general 에 `Read(...)` 만 넣으면 일반 사용자가 파일을 고칠 수 있다.** 쓰기
  차단은 `Edit`·`Write`·`NotebookEdit` 세 개를 따로 적어야 한다
- **`permissions` 를 `null` 이나 목록으로 적으면 적재가 거부된다.** 합침이 뒷값을
  취하므로 덧씌움의 `{"permissions": null}` 이 공통의 deny 를 통째로 지운다.
  `load_settings_file` 의 모양 검증이 그것을 먼저 막는다
- **파일이 아예 없으면 조용히 빈 조각이 된다.** 없는 것은 정상 경로라 로그에 안
  남는다. 깔았는지는 파일 존재로 본다
- **JSON 이 깨져 있으면 기동이 아니라 요청이 실패한다.** 읽기 실패는 예외로 낸다.
  deny 가 빠진 채로 도는 것보다 낫다는 판단이다

## 훅을 본보기에 두지 않는 이유

원본 `runtime/bot-settings*.json` 을 그대로 복사하면 안 된다. 그 파일의
`PreToolUse` 훅이 원본 고정 경로의 `progress_hook.py` 를 인자 없이 부르는데,
이 판은 요청마다 진행 로그 경로를 인자로 받는 훅을 따로 붙인다
(`engine/claude.py` 의 `progress_hook_settings`). 훅 목록은 이어 붙으므로 한
턴에 둘 다 실행된다. 본보기에는 훅을 두지 않는다.

## 엔진 기본 PreToolUse 가드는 디스패처 하나로 돈다

`engine/claude.py` 의 `guard_hook_settings()` 는 PreToolUse 에 `matcher "*"` 항목 하나만 싣는다.
`guard/pretool/dispatch.py` 가 훅 입력을 한 번 읽고 가드를 같은 프로세스에서 `dispatch.ORDER` 순서로 돌린다.
도구 호출마다 가드 수만큼 파이썬 프로세스를 띄우던 것을 하나로 줄였다.

    Bash 만     turn_budget, restart_guard, install_guard, scan_guard, sleep_poll_guard, long_run_guard, wide_grep_guard, wrapper_bypass_guard, glob_nomatch_guard(command 를 고치는 가드 뒤)
    모든 도구   credential_read_guard, grep_syntax_guard, commit_bypass_guard, serial_read_guard, delegation_guard, plan_steps(승인 관문),
                repeat_guard, browser_route_guard, vendor_path_guard, fetch_blocked_domain_guard, fetch_repeat_guard, circuit_guard

규칙은 `guard/hookkit.run_guards` 에 있다.

- 첫 거부에서 멈춘다. 뒤 가드는 돌지 않는다. 앞 가드가 거부한 호출에 install_guard 표지가
  남지 않는다
- 거부 사유 끝에 `[가드: <이름>]` 을 붙인다. 가드는 자기 거부를 사유 첫머리 표식으로 알아보므로 앞에 붙이지 않는다
- 앞 가드가 낸 맥락은 뒤 가드가 거부해도 거부 응답의 `additionalContext` 로 함께 낸다
- scan_guard 의 find 재작성(`updatedInput`)과 그 안내는 뒤 가드가 거부하면 버린다. 뒤 가드는 재작성 전 입력을 본다
- 두 가드가 같은 필드를 고치면, 뒤 가드를 앞선 결과에 한 번 더 돌려 두 재작성을 모두 남긴다. 거부 판정은 원본
  입력의 것이다. 다시 돌려 고칠 것이 없으면 뒤 안내도 뺀다. glob_nomatch_guard 는 명령 전체를 eval 로 감쌀 수 있어
  command 를 고치는 다른 가드 뒤에 둔다
- 엔진은 heredoc 이나 `<` 가 든 Bash 명령(따옴표 안의 `<=` 포함)의 표준입력을 닫지 않아, 표준입력을 읽는 프로그램이
  제한 시간까지 멈춘다. glob_nomatch_guard 가 `<` 가 든 명령 앞에 `exec </dev/null` 을 붙인다. 안내는 넣지 않는다
- 예외를 낸 가드, 불러오지 못한 가드는 기록하고 건너뛴다. 예전 가드마다의 "실패해도 도구를 막지 않는다" 와 같다
- 기록은 `$SCA_STATE_DIR/pretool-guards.jsonl` 한 파일이다. 거부(`deny`), 맥락 주입(`context`), 재작성(`rewrite`),
  가드 예외(`error`)마다 `time, session, guard, tool, decision, reason` 한 줄을 쓴다. turn_budget, scan_guard,
  sleep_poll_guard 가 따로 쓰던 선택 기록(`TURN_BUDGET_LOG`, `SCAN_GUARD_LOG`, `SLEEP_POLL_GUARD_LOG`)은 읽는 코드가 시험뿐이라
  이 기록으로 옮겼다
- 트랜스크립트는 한 번 읽어 가드끼리 나눠 쓴다. 기다린 가드(serial_read_guard 의 형제 호출 대기)는 다시 읽어 뒤 가드에
  넘긴다. 디스패처 제한 시간은 `GUARD_DISPATCH_TIMEOUT_SEC`(60초)로 적어 둔다.
- scan_guard 는 혼자 돌리면 Grep, Glob, 파일 도구도 보지만 디스패처에서는 예전 등록대로 Bash 에만 건다

## 턴 상한에 닿은 도구 결과에 마무리 안내를 붙인다

위임 턴에서 상한이 차면 `main_direct_guard` 가 메인의 모든 호출을 거부하지만 모델은 경과 시간과 토큰을 볼 수 없다.
`guard/posttool/cap_notice` 가 `PostToolUse`, `PostToolUseFailure` 에서 같은 판정(`agent_cap.reached`)을 해, 상한을 넘긴
호출의 결과에 다음 호출이 거부된다는 안내를 붙인다. 경과 시간이 상한의 마지막 20%(토큰 마무리 예약과 같은 비율)에 든
결과에는 남은 초와 긴 쓰기를 시작하지 말라는 안내를 붙인다. 이 구간에서 메인이 새로 부르는 작업자는 `agent_cap` 이
거부한다(백그라운드 작업자 제외). 작업자가 상한 뒤에 돌아와 턴이 그만큼 길어지기 때문이다. 직접 호출은 막지 않고,
그보다 앞에 시작한 긴 생성은 막지 못한다. 단일 루프 턴의 `Write`, `Edit` 는 모델이 시간 상한 전에 쓰기 시작한
것(직전 도구 결과가 상한 전)이면 상한 뒤에 도착해도 `main_direct_guard` 가 저장한다. 거부하면 다음 턴이 같은 내용을
다시 쓴다. 요청에 붙은 백그라운드 명령 블록만 든 `Bash` 도 바로 돌아오므로 같은 조건에서 실행한다. 같은 응답의 앞
호출이 끝나기를 기다리다 상한을 넘긴 경우가 여기에 든다. 그 밖의 명령 실행과 토큰 상한은 그대로 거부한다.

경과 시간에는 턴 중에 장비가 잠든 시간을 넣지 않는다. 엔진이 같은 순간에 찍어 넘기는 `TURN_DEADLINE`(벽시계)과
`TURN_DEADLINE_MONO`(잠든 동안 멈추는 시계)의 차이가 늘어난 만큼이 잠든 시간이다(`turn_budget.slept_seconds`).

작업자도 메인의 경과 시간을 볼 수 없어, 작업자의 도구 결과에도 같은 구간부터 남은 초를, 상한 뒤에는 바로 반환하라는
안내를 붙인다. 기준은 메인 요청의 시작 시각이고 토큰·호출 수 상한은 알리지 않는다. 고치던 파일을 정리하고 돌아와야
하므로 호출을 거부하지는 않는다. 백그라운드 작업이 켜진 환경에서는 메인이 기다리는지 알 수 없어 붙이지 않는다.
claude 엔진에만 적용한다.

## 스크립트가 버린 작업자 보고를 되돌려 준다

REPL 스크립트가 작업자를 `await` 하지 않고 끝나도 작업자는 백그라운드로 남지 않는다. REPL 호출은 작업자가 모두 끝난
뒤에 돌아오고 보고는 결과에 실리지 않는다. `guard/posttool/lost_worker_report` 가 `REPL` 의 `PostToolUse` 에서 이 경우를
찾아, 그 스크립트가 부른 작업자의 마지막 보고를 세션의 `subagents/` 기록에서 읽어 붙인다. 보고마다 4,000자까지 싣고
넘으면 기록 경로를 함께 적는다. 기다리는 시간 자체는 줄이지 못하므로 단일 루프 지침에 `await` 규칙을 둔다.

## 429·시간 초과가 이어진 도구와 호스트는 쿨다운한다

`guard/pretool/circuit_guard` 가 거부하고 `guard/posttool/circuit_record` 가 `PostToolUse`, `PostToolUseFailure` 에서
결과를 센다. 상태는 `$SCA_STATE_DIR/tool-circuit.json` 이고 그 봇의 모든 턴이 함께 쓴다.

- 대상: `WebSearch` 와 MCP 도구는 도구 이름, `WebFetch` 와 curl·wget 은 호스트(명령에 호스트가 하나일 때). 다른 도구는 세지 않는다
- 진입: 10분 안의 429·시간 초과 2회 연속. 응답에 `Retry-After` 가 있으면 1회로 진입한다
- 길이: `Retry-After`(최대 10분), 없으면 60초. 그동안의 호출은 남은 시간과 대체 경로를 담아 바로 거부한다
- 복구: 만료 뒤 첫 호출 1건만 통과시킨다. 성공하거나 다른 오류면 닫고, 429·시간 초과면 다시 연다
- 임계값과 시간은 `guard/tool_circuit.py` 의 상수다
- claude 엔진에만 적용한다. codex, agy 는 PreToolUse 가드만 등록해 결과를 셀 수 없다
- 도구 안에서 스스로 재시도하는 시간(MCP 서버, 스크립트 내부의 sleep)은 첫 호출에서는 줄이지 못하고, 거부되는 재호출부터 없어진다

가드마다 `check(call)` 이 있고, 각 모듈의 `HOOK_SCRIPT` 는 그 가드 하나만 같은 응답 모양과 기록으로 돌린다.

## 본보기를 까는 명령

    tools/install-settings.py <봇이름> [--state-dir 경로]

동봉한 본보기(`src/slack_cli_agent/assets/engine/`)를 상태 디렉터리로 옮긴다.
`__STATE__` 자리는 그 봇의 상태 디렉터리 권한 경로 표기로 바뀐다 — 홈 아래면
`~/...`, 밖이면 `//절대경로`.

**이미 있는 파일은 건너뛴다.** 설치물 갱신이 운영물을 덮으면 안 된다는 규칙
그대로다(docs/packaging-boundary.md). 그래서 이미 도는 봇에 돌려도 손으로 고친 내용이
사라지지 않는다.

**그 대가로 본보기를 고쳐도 도는 봇에는 안 들어간다.** 2026-11-09 에 공통 파일의
`Read(~/.claude/**)` 를 덧씌움으로 옮겼지만 신지 운영물에는 11-18 까지 남아,
소유자 턴이 자기 memory 와 세션 기록을 못 읽었다. 그래서 차이를 출력하는 점검을 둔다.

    tools/install-settings.py <봇이름> --check

- 보고 대상: 본보기에 있는데 운영물에 없는 파일과 deny 항목, 본보기에서 뺐는데
  운영물에 남은 항목. 운영물이 더 넓은 패턴(`Read(~/.config/**)`)으로 이미 막는
  항목은 보고하지 않는다
- 운영물에만 있는 그 밖의 항목은 조직이 더한 것과 구분이 안 되므로 보고하지
  않는다. 그래서 본보기에서 deny 를 뺄 때는 `install-settings.py` 의 `RETIRED`
  표에 그 항목을 함께 적는다
- `tools/manifest-audit.sh` 가 하루 한 번 프로필이 있는 봇 전부를 대조하고, 차이가
  있으면 소유자에게 DM 을 보낸다. 결과는 어긋남이 없어도 그 로그에 남는다

차이를 손으로 옮기지 않는다. 같은 명령의 `--sync` 가 운영물을 본보기에 맞춘다.

    tools/install-settings.py <봇이름> --sync

- 하는 일은 둘뿐이다 — `RETIRED` 에 적힌 항목을 지우고, 본보기에 있는데 운영물의
  더 넓은 항목도 막지 않는 항목을 더한다. 운영물에만 있는 그 밖의 항목은 그대로 둔다
- 고치기 전 내용을 `settings-claude.json.bak-sync` 로 남기고, 쓴 뒤 모양 검증을
  한 번 더 돈다. deny 가 비게 되는 수정은 멈춘다
- 쓰기만 하고 재기동은 하지 않는다. 적용은 다음 엔진 호출부터다

`tools/new-bot.sh` 는 claude 봇을 만들 때 이 명령을 부른다. 다른 엔진은 아직
본보기가 없다.

본보기 내용은 손 확인으로 두지 않는다. `tests/unit/test_settings_asset.py` 가
`load_settings_file` 의 모양 검증을 통과하는지, 깐 뒤 합친 결과에 deny 가
남는지, 훅이 둘로 늘지 않는지를 본다.

## Langfuse 훅 본보기

봇 코드가 기대하는 훅 동작(턴 시작을 `SCA_REQUEST_RECEIVED_AT` 로, trace id 를
`SCA_LANGFUSE_TRACE_ID` 와 `bot_trace_claims` 로 받는 것)은 저장소의
`src/slack_cli_agent/assets/engine/hooks/langfuse_hook.py.asset` 에 둔다.
langfuse-observability 플러그인 1.2.2 복사본에 운영 추가분을 더한 파일이고,
출처와 MIT 라이선스는 같은 폴더의 `langfuse_hook.NOTICE` 에 있다.
`.py` 가 아닌 이유는 린트·타입 검사가 3800줄 복사본을 훑지 않게 하려는 것이다.

- `install-settings.py <봇> --check` : 운영 `engine/hooks/langfuse_hook.py` 가 본보기와 바이트가 다르면 줄 차이를 보고한다. 훅이 없는 봇은 보고하지 않는다
- `--install-hook` : 훅이 없을 때만 깐다
- `--sync-hook` : 다르면 `.bak-sync` 백업을 남기고 덮는다(백업이 이미 있으면 `.bak-sync.2` 식으로 번호를 붙여 덮어쓰지 않는다). `--sync` 는 훅을 건드리지 않는다
- `langfuse-hook.sh` 래퍼는 봇마다 경로가 달라 본보기에 넣지 않았다

## 본보기가 막는 것

공통 파일은 읽기만 막는다 — `~/.ssh`, `~/.aws`, `~/.config` 의 gcloud·gh·op,
`~/.claude/.credentials.json`, `~/.claude/session-env`, `~/Library` 의
Keychains·Cookies·Application Support·Mail·Messages·Safari·Containers·
Group Containers, `~/.mcp.json`, 자격 파일 이름 패턴, `.env*`.
`~/.config`·`~/Library` 전체를 막으면 `~/Library/Caches/ms-playwright`,
`~/.config/pw-session` 같은 작업 경로까지 거부돼 이 목록으로 좁혔다. 여기에 그 봇 자신의
`credentials.json` 을 읽기·쓰기·고치기로 막고, `engine/` 아래는 쓰기·고치기만
막는다. `state.db` 와 `audit.jsonl` 도 쓰기·고치기만 막는다.

**`engine/` 전체 읽기 차단은 2026-12-01 에 비밀값 파일만 막는 쪽으로 좁혔다.**
그 전에는 봇이 자기 `settings-claude*.json` 과 `hooks/` 를 못 읽어, 무엇이 왜
막혔는지 자기 설정으로 확인할 수 없었다. 경로를 읽는 `ls`, `cat` 같은 Bash 명령도
같은 Read deny 에 걸려 거부된다. 지금 읽기를 막는 것은 이름에 `env` 가 든 파일
(`langfuse.env` 와 그 백업)과 `engine/gemini-home/**`(엔진 홈 아래 `.claude.json`,
`.gemini` 자격) 둘이다. 쓰기는 그대로 막으므로 봇이 자기 권한을 고칠 수는 없다.

general 덧씌움은 `Bash`, `Edit`, `Write`, `NotebookEdit` 넷과
`Read(~/.claude/**)` 를 막는다. trusted, operator_full 덧씌움은
`Read(~/.claude/**)` 하나만 든다.

**`~/.claude` 전체 읽기 차단은 공통이 아니라 소유자 밖 수준 덧씌움에 둔다
(2026-11-09).** 공통에 두면 덧씌움이 지우지 못해 소유자 턴도 실행기 세션
기록(`~/.claude/projects/*/*.jsonl`)과 auto memory 를 못 읽는다. 경로를 읽는
`ls`, `grep` 같은 Bash 명령도 같은 Read deny 에 걸려 거부된다. 소유자 턴에서
막아야 할 자격증명은 공통의 `.credentials.json`, `session-env` 와 owner
덧씌움의 token, api key, secret 패턴이 그대로 막는다.

조직마다 더 막을 것이 있다. 회사 문서 경로, 사내 자격 파일 자리 같은 것은 깐 뒤
운영물 쪽 파일에 더한다. 그 값은 조직 고유값이라 본보기에 넣지 않는다.

## `Read(~/.claude/**)` 가 자동 memory 쓰기를 막는다 (2026-09-27)

2026-11-09 부터 이 차단은 소유자 밖 수준에만 걸린다. 아래 심볼릭 링크 우회는
소유자 밖 수준 턴이 memory 를 써야 하는 봇에만 필요하다.

공통 차단 `Read(~/.claude/**)`는 자동 memory 기능의 저장 위치
`~/.claude/projects/<프로젝트>/memory/`도 함께 막는다. Claude Code는 읽기
거부 경로에는 쓰기도 거부하므로, 봇이 memory에 새 파일을 쓰려는 요청이
"Read deny rule"로 실패한다. 신지에서 09-22 이후 memory 쓰기가 전부 막혀
있었고, 09-27에 슬랙 스레드(신지 본인이 원인·해결책을 직접 진단)를 근거로
고쳤다.

**해결책 — memory 실체를 상태 디렉터리로 옮기고 원래 자리는 심볼릭 링크로
둔다.** `~/.claude/**` 차단 범위는 그대로 두면서, 봇이 실제로 쓰는 경로에는
`.claude`가 들어가지 않게 한다.

```bash
mkdir -p ~/.<봇이름>/memory
cp -a ~/.claude/projects/<프로젝트 슬러그>/memory/. ~/.<봇이름>/memory/   # 기존 내용이 있으면
rm -rf ~/.claude/projects/<프로젝트 슬러그>/memory
ln -s ~/.<봇이름>/memory ~/.claude/projects/<프로젝트 슬러그>/memory
```

`~/.<봇이름>/memory`는 본보기의 deny 목록(`engine/`, `credentials.json`,
`state.db`, `audit.jsonl`)에 없으므로 이 경로로는 정상적으로 쓰기가
된다. `~/.claude/projects/.../memory` 쪽은 Claude Code 자신이 프로젝트
컨텍스트를 읽어들일 때만 쓰이므로 심볼릭 링크로도 문제없다.

**적용 상태(2026-09-27)** — 신지(데이터 13개 파일, 마이그레이션 완료),
레이(빈 디렉터리, 심볼릭 링크로 교체), 아스카(아직 프로젝트 디렉터리 자체가
없어 미리 심볼릭 링크를 걸어 둠 — 첫 memory 쓰기부터 안전).

**새 봇을 만들 때** `tools/new-bot.sh`가 이 심볼릭 링크까지 자동으로 만들지
않는다. 지금은 손으로 위 명령을 실행해야 한다 — 본보기(`install-settings.py`)
쪽에 이 단계를 넣는 것은 별도 과제로 남겨 둔다.
