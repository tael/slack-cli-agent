# Agent Instructions

## 방향 (2026-09-15 사용자 지시)

설치하면 바로 쓸 수 있는 패키징을 지향한다. 소스코드와 쓰는 사람이 고쳐 가는 영역을 나눠 관리한다.

    설치물   pip 로 설치되는 것. `src/slack_cli_agent/` 와 패키지에 동봉하는 기본 자료
    운영물   봇마다 달라지는 것. 프로필 JSON, 상태 디렉터리, 플러그인 모듈

그 봇에만 해당하는 값이나 문구를 설치물에 넣지 않고, 설치물 갱신이 운영물을 덮어쓰지 않게 한다.
경계 상세와 지금 어긋난 것은 [docs/packaging-boundary.md](docs/packaging-boundary.md). 새 파일 위치를 정할 때 먼저 본다.

## 원본이 동작의 기준

- 이 저장소는 `~/Projects/mametchi-slack-bot/bot.py` 를 다시 쓴 것이다. 읽기 전용으로 참조한다
- 기능이 안 돌면 원인을 추정하기 전에 원본의 같은 기능과 대조한다
- 원본과 다르게 할 이유는 커밋 메시지나 `docs/` 에 적는다. 이유 없는 차이는 옮기다 생긴 차이로 본다

## 주석과 이름

**Comments and names:** read the 주석 규약 section in [docs/coding-rules.md](docs/coding-rules.md) before you write or edit code here. Code is not a log — no dates, incident stories, measurements, ticket ids, or restatements of the line below. Everyone and every agent editing this repo follows it.

- Comments, docstrings and identifiers are English. Keep them short.
- String literals are not covered: user-facing text, logs and exception messages stay Korean.
- Check your edits with `python3 tools/check_comments.py` and `python3 tools/check_identifiers.py`. The same two checks run as `tests/unit/test_comment_convention.py` and `tests/unit/test_ascii_identifiers.py`, so CI blocks what you skip.
- The pre-commit hook checks an export of the index, so what it passes is what the commit holds, and a violation fixed only in the work tree still blocks it. The push gate reads the commit, and CI reads the tree merged with main.

## 규칙 색인

- 규칙 표(ID·장치·상태)와 주석·코드 규약 상세: [docs/coding-rules.md](docs/coding-rules.md)
- 시험 규칙(시험 선행, 시험 실행 명령, 시험 안에서 pytest 재실행 금지): [tests/AGENTS.md](tests/AGENTS.md)
- 브랜치·머지·배포·롤백·커밋 전 검사 우회 금지, Beads 동기화 개념: [docs/dev-workflow.md](docs/dev-workflow.md), 운영 절차 [docs/OPERATIONS.md](docs/OPERATIONS.md)
- 설치물·운영물 경계: [docs/packaging-boundary.md](docs/packaging-boundary.md)
- 이 파일의 줄 수 상한은 150줄이다. 상세 규칙은 위 문서에 쓰고 여기에는 색인만 둔다

## 핫 파일

- `.github/hot-files.txt` 의 파일을 건드린 PR 에는 `hot-file` 라벨이 자동으로 붙는다. 같은 핫 파일을 건드리는 다른 열린 hot-file PR 이 있으면 그 PR 이 머지될 때까지 기다린 뒤 rebase 한다
- 같은 핫 파일에 대한 작은 수정은 PR 하나로 묶는다

## 코드 규약

- 사용자 대면 문자열, 로그, 예외 메시지는 한국어로 쓴다
- 개발 작업은 검증까지가 한 단위다. 시험 통과·머지·설정 반영으로 완료 보고하지 않는다. 반영한 동작이 실제 실행(운영 턴 또는 sim)에서 의도한 경로로 돌았는지 audit·transcript·로그로 확인하고, 확인하지 못한 것은 미확인으로 적는다

## 명령

- 가상환경 `.venv` (`uv sync --extra dev`). 맨 `python3` 는 홈브루 쪽이라 쓰지 않는다
- 검사는 `tools/checks.sh` 하나로 정의한다. 하위 명령은 `lint`, `type`, `comments`, `identifiers`, `test` 다. pre-commit 훅, 푸시 전 게이트, CI 가 모두 이 스크립트만 부른다 — 훅과 CI 가 다른 룰을 보는 일을 구조로 막는다. 새 검사도 워크플로에 직접 쓰지 않고 이 스크립트에 넣는다
- 린트 `tools/checks.sh lint`. 켤 규칙은 pyproject `[tool.ruff.lint] select`. CI 는 uv.lock 에 고정한 판(`uv run --no-sync ruff check src tests tools`)으로 막는다. `tools` 는 검사기가 있는 곳이라 같은 규칙으로 본다
- 타입 `tools/checks.sh type`. `mypy src tests` 를 한 번 돌려 src 는 오류 0 건을 유지하고, tests 는 파일별 오류 수 기준선(`tools/mypy_tests_baseline.json`)보다 늘면 막는다. 새 파일은 0 건이어야 하고, 줄이면 `uv run --no-sync python tools/check_mypy_tests.py --update` 로만 기준선을 낮춘다. pytest 는 dev 의존에 있어야 한다(없으면 fixture 표기가 풀려 오류가 수백 건 난다). pre-commit 훅(`.beads/hooks/pre-commit`)과 CI 가 막는다
- 푸시 전 검사 `tools/prepush-tests.sh`. pre-push 훅이 부른다. 기본은 10초 안팎의 빠른 게이트다 — 추적 파일만 담은 export 에서 lint·comments·identifiers·policy 를 병렬로 돌리고, 푸시가 바꾼 파일에 관련된 unit 만 돈다(`tools/prepush_select.py`: 변경된 tests/unit 파일, 변경 모듈 이름의 시험, 변경 모듈을 import 하는 시험. 150개를 넘으면 변경된 시험 파일만). `-m "not slow and not real_cli"`, 1초 시간 게이트는 CI 몫이라 배수 5로 푼다. 전체 스위트(slow 포함)와 type 은 CI 가 돌린다 — type 은 pre-commit 훅도 본다. 옛 전체 게이트는 `SCA_PUSH_FULL=1 git push` 로 필요할 때 돌린다
- 푸시 게이트는 브랜치를 rebase·merge·reset 하지 않는다. 하는 일은 `origin/main` fetch 와 `git merge-tree` 읽기뿐이다. main 은 PR 이 최신일 것을 요구하지 않고(strict 꺼짐), 통합은 CI 가 PR 머지 ref 로 본다. 푸시 뒤 non-fast-forward 는 원격 브랜치가 앞서 있다는 뜻이지 훅이 한 일이 아니다
- 푸시 게이트의 한계: 로컬 통과가 CI 통과를 뜻하지 않는다. 관련 시험 선택은 import 정적 스캔이라 문자열·데이터 파일로만 닿는 시험은 CI 가 잡는다. 다른 판 Python 전용 실패도 CI 매트릭스 몫이다
- 충돌이 있으면 푸시를 막는다. GitHub 이 `refs/pull/N/merge` 를 만들지 못해 run 이 생성되지 않고, PR 에는 실패가 아니라 체크 0건으로 뜬다. 체크가 없는 것을 통과나 설정 오류로 읽지 않는다 — `gh pr view N --json mergeable` 을 본다

## 이슈 추적

- 작업 추적은 bd(beads). 상세는 `bd prime`
- 커밋과 푸시는 지시가 있을 때만 한다
- 푸시 전 게이트는 `.venv` 하나로만 unit 을 돌린다. 다른 판은 돌리지 않는다

## Non-Interactive Shell Commands

**ALWAYS use non-interactive flags** with file operations to avoid hanging on confirmation prompts.

Shell commands like `cp`, `mv`, and `rm` may be aliased to include `-i` (interactive) mode on some systems, causing the agent to hang indefinitely waiting for y/n input.

**Use these forms instead:**
```bash
# Force overwrite without prompting
cp -f source dest           # NOT: cp source dest
mv -f source dest           # NOT: mv source dest
rm -f file                  # NOT: rm file

# For recursive operations
rm -rf directory            # NOT: rm -r directory
cp -rf source dest          # NOT: cp -r source dest
```

**Other commands that may prompt:**
- `scp` - use `-o BatchMode=yes` for non-interactive
- `ssh` - use `-o BatchMode=yes` to fail instead of prompting
- `apt-get` - use `-y` flag
- `brew` - use `HOMEBREW_NO_AUTO_UPDATE=1` env var

<!-- BEGIN BEADS INTEGRATION v:1 profile:minimal hash:970c3bf2 -->
## Beads Issue Tracker

This project uses **bd (beads)** for issue tracking. Run `bd prime` to see full workflow context and commands.

### Quick Reference

```bash
bd ready              # Find available work
bd show <id>          # View issue details
bd update <id> --claim  # Claim work
bd close <id>         # Complete work
```

### Rules

- Use `bd` for ALL task tracking — do NOT use TodoWrite, TaskCreate, or markdown TODO lists
- Run `bd prime` for detailed command reference and session close protocol
- Use `bd remember` for persistent knowledge — do NOT use MEMORY.md files

**Architecture in one line:** issues live in a local Dolt DB; sync uses `refs/dolt/data` on your git remote; `.beads/issues.jsonl` is a passive export. See https://github.com/gastownhall/beads/blob/main/docs/SYNC_CONCEPTS.md for details and anti-patterns.

## Agent Context Profiles

The managed Beads block is task-tracking guidance, not permission to override repository, user, or orchestrator instructions.

- **Conservative (default)**: Use `bd` for task tracking. Do not run git commits, git pushes, or Dolt remote sync unless explicitly asked. At handoff, report changed files, validation, and suggested next commands.
- **Minimal**: Keep tool instruction files as pointers to `bd prime`; use the same conservative git policy unless active instructions say otherwise.
- **Team-maintainer**: Only when the repository explicitly opts in, agents may close beads, run quality gates, commit, and push as part of session close. A current "do not commit" or "do not push" instruction still wins.

## Session Completion

This protocol applies when ending a Beads implementation workflow. It is subordinate to explicit user, repository, and orchestrator instructions.

1. **File issues for remaining work** - Create beads for anything that needs follow-up
2. **Run quality gates** (if code changed) - Tests, linters, builds
3. **Update issue status** - Close finished work, update in-progress items
4. **Handle git/sync by active profile**:
   ```bash
   # Conservative/minimal/default: report status and proposed commands; wait for approval.
   git status

   # Team-maintainer opt-in only, unless current instructions forbid it:
   git pull --rebase
   bd dolt push
   git push
   git status
   ```
5. **Hand off** - Summarize changes, validation, issue status, and any blocked sync/commit/push step

**Critical rules:**
- Explicit user or orchestrator instructions override this Beads block.
- Do not commit or push without clear authority from the active profile or the current user request.
- If a required sync or push is blocked, stop and report the exact command and error.
<!-- END BEADS INTEGRATION -->

<!-- BEGIN BEADS CODEX SETUP: generated by bd setup codex -->
## Beads Issue Tracker (Codex)

Use the `beads` skill at `.agents/skills/beads/SKILL.md` (project install) or `~/.agents/skills/beads/SKILL.md` (global install) for Beads workflow guidance, then use the `bd` CLI for issue operations.

- Run `bd prime` when Beads context is missing or stale. Codex 0.129.0+ can load Beads context automatically through native hooks; use `/hooks` to inspect or toggle them.
- Keep persistent project memory in Beads via `bd remember`; do not create ad hoc memory files.
<!-- END BEADS CODEX SETUP -->
