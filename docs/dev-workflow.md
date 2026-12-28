# 브랜치·배포·이슈 추적 규약

CLAUDE.md 에 있던 절을 그대로 옮긴 문서다. 색인은 [AGENTS.md](/AGENTS.md) 에 있다. 이슈 등록부터 종결까지의 절차는 [WORKFLOW.md](/WORKFLOW.md) 에 있다.

## 브랜치와 머지

2026-12-10 부터 main 직접 푸시를 쓰지 않는다. 충돌이 잦아 PR 머지로 바꿨다.

- main 은 트렁크이자 보호 브랜치다. 직접 push 하지 않는다. GitHub 보호 설정이 PR 없는 머지, force push, 브랜치 삭제를 막는다
- 모든 변경은 `feat/*`, `fix/*`, `chore/*` 짧은 브랜치에서 작업하고 PR 로 main 에 넣는다. 한 PR 은 한 목적이다
- 머지는 rebase merge 만 쓴다. 저장소 설정에서 squash merge 와 merge commit 을 끈다. 커밋이 각각 main 에 남으므로 커밋마다 한 목적을 갖게 나눈다. PR 본문에 변경 요약과 시험 결과를 적는다
- 머지 조건은 필수 체크 `all-green` 과 `guard-gate`([guard-gate.md](/docs/guard-gate.md)) 통과다. `all-green` 은 `lint`, `unit (3.11)`, `unit (3.15.3)` 이 모두 성공해야 한다. 3.11 은 `requires-python` 하한이고 3.15.3 은 `.python-version` 에 고정한 운영 판이다. 빨간불인 PR 을 머지하지 않고, 원인을 고친 커밋을 그 브랜치에 올린다
- 리뷰 승인은 요구하지 않는다(승인자 0). 1인 저장소라 작성자가 자기 PR 을 승인할 수 없어 승인 요구가 머지를 막는다. AI 리뷰는 코멘트로만 게시하고 필수 체크로 걸지 않는다 — LLM 판정의 비결정성을 머지 조건으로 만들지 않는다
- 최신 main 동기화를 머지 조건으로 걸지 않는다(strict 끔). 동시 macOS 잡 상한이 5개이고 PR 1건이 2개를 쓰므로, strict 는 머지마다 열린 PR 전부를 재실행시켜 머지를 직렬화한다. 머지 전 조합 검증이 비는 것은 남는 위험이다. 조합 파손이 실제로 나면 그때 켠다
- `cancelled` 로 끝난 잡의 단계 수가 0 이고 러너 이름이 비면 러너를 받지 못한 것이고 실패가 아니다. `gh run rerun <run> --failed` 로 다시 돌린다. 이것을 실패로 집계하면 CI 실패율이 부풀려진다. `rerun-unassigned` 워크플로가 tests run 이 끝날 때 `tools/rerun_unassigned.sh` 로 이것을 판정해 3번째 시도 전까지 자동으로 다시 돌린다. 잡 annotation 에 러너 미할당 문구가 있어야 하고, 실패한 잡이 있거나 새 run 에 밀려 취소됐거나 같은 PR 브랜치에 더 새 run 이 있으면 돌리지 않는다. 러너를 못 받은 run 의 결론은 `cancelled` 가 아니라 `failure` 로 남는다. main push run 이 시간 예산 초과(`over the … budget for tests not marked slow`)만으로 실패했을 때도 같은 시도 상한 안에서 `--failed` 로 다시 돌린다. 실패한 시험이 모두 이 문구여야 하고 assertion 실패·수집 오류가 섞이면 돌리지 않는다. PR run 은 대상이 아니다. 시도 상한까지 실패한 main push run 과 시간 예산 초과 말고 다른 이유로 실패한 main push run 은 `tools/open_main_failure_issue.sh` 가 `P1`·`bug` 이슈 1건으로 등록한다(데몬이 맡는다). 본문의 `sca-main-failure` 표식은 실패한 잡 이름과 시험 id 의 해시라서, 같은 표식의 열린 이슈가 있으면 만들지 않는다. 러너 미배정 취소만 남은 run 은 등록하지 않는다. 두 스크립트의 조회가 404 나 5xx 로 실패하면 `tools/gh_read.sh` 가 15·30·60·120·240초 간격으로 최대 6번 시도하고(스크립트마다 시작 후 600초까지) 실패한 호출의 경로를 로그에 남긴다. 재실행과 이슈 등록은 반복하지 않는다. 그래도 잡 목록이나 취소 원인을 읽지 못하면 실패한 main push run 은 원인 미확인으로 적은 이슈를 run 마다 1건 등록하고, 그 밖의 run 은 아무것도 쓰지 않고 오류로 끝난다
- `macos` 잡(필수 아님)은 main push 에서만, 마지막으로 `macos` 가 성공한 main 커밋 이후 관련 파일이 바뀌었을 때만 돌린다. `macos-scope` 잡이 `tools/macos_scope.py` 로 판정하고, 관련 파일 목록은 그 파일의 `RELEVANT` 한 곳에만 둔다. 성공한 기준 커밋이나 변경 파일을 알아내지 못하면 돌린다. 건너뛴 잡의 결론은 성공이고 `all-green` 조건은 바뀌지 않는다. 러너를 받지 못해 취소된 뒤 무관한 커밋이 이어져도 기준이 그대로라 다음 push 가 다시 돌린다
- 머지된 브랜치는 머지 직후 지운다. 머지되지 않은 브랜치는 남긴다
- 히스토리 재작성과 강제푸시를 하지 않는다. 원격 브랜치는 main 과 PR 브랜치뿐이다. 2026-12-12 에 `deploy` 브랜치를 없앴다(마지막 내용은 태그 `archive/deploy-20261212`)

## 배포

- 운영 절차는 `docs/OPERATIONS.md` 를 따른다. 2026-12-13 부터 머지가 곧 배포다 — 호스트마다 `scripts/autosync.sh` 가 5분마다 운영 체크아웃을 필수 체크를 통과한 `origin/main` 으로 옮기고, 감독이 유휴 때 봇을 재기동한다. `scripts/deploy.sh` 는 롤백과 즉시 반영용으로 남는다
- main 이 트렁크다. 모든 커밋은 PR 머지로 main 에 모이고, 운영 체크아웃(봇 가상환경이 editable 로 가리키는 트리)은 main 에서만 받는다. 코드를 넣는 경로는 `scripts/autosync.sh` 와 `scripts/deploy.sh` 다. 배포는 머지 뒤에만 돈다. 스크립트는 푸시하지 않는다
- 인자 없는 `scripts/deploy.sh` 는 개발 체크아웃 main 의 HEAD 를 배포한다. 개발 트리가 main 이 아니면 중단하고, 대상이 `origin/main` 의 조상이 아니면 배포를 거부한다
- 운영 체크아웃은 upstream 없는 로컬 `main` 에 두고 `.beads/hooks` 를 건다. 그래서 운영에서 직접 커밋하면 pre-commit 이 거부한다. 2026-12-12 까지 운영 `deploy` 브랜치에 직접 커밋한 5건이 main 에 없었고, 그중 2건은 배포의 reset 이 말없이 지웠다. 스크립트는 원격 브랜치·태그 어디에도 없는 운영 커밋이 있으면 옮기지 않고 멈춘다
- 운영 체크아웃이 main 이라 감독의 설치본 갱신 재기동이 켜진다. deploy.sh 는 설치본이 운영 체크아웃인 봇 전부(launchd 감독이 있는 것)를 재기동하고 기동 커밋을 확인한다. 다른 호스트의 봇(서버의 레이·아스카)은 `~/.config/slack-cli-agent/deploy-remotes` 에 적어 두면 같은 단계로 함께 배포한다(`scripts/deploy-remote.sh`)
- 운영 체크아웃을 손으로 체리픽하거나 `git reset` 하지 않는다. 내용은 같고 해시만 다른 커밋이 생기고, 재기동 확인은 그 트리와 그 트리로 뜬 프로세스를 맞춰 봐서 아무도 갱신하지 않은 트리도 일치로 나온다
- 롤백은 `scripts/deploy.sh --to <sha>`. 롤백하면 autosync 가 멈추고(source rollback), 인자 없는 `scripts/deploy.sh` 가 다시 푼다. 되돌릴 지점은 `deploy-rollback-*` 태그로 남긴다. 롤백 대상은 태그나 운영 체크아웃에서 해석하므로 트렁크 조건을 적용하지 않는다
- 배포 전 판정은 `tools/require_checks.sh <커밋>` 이다. main 보호 설정의 필수 체크 목록을 읽어 그 커밋의 check-run 결과가 전부 success 인지 본다. 운영 트리에서 전체 시험을 다시 돌리지 않는다 — CI 가 본 트리와 같은 커밋이고, 운영 트리를 옮긴 뒤 실패해 되돌리는 경로보다 옮기기 전에 막는 쪽이 짧다. 롤백(`--to`)은 이 판정을 건너뛴다 — 이미 운영에 떠 있던 커밋이고 옛 커밋은 check-run 이 남아 있지 않다
- 기동 뒤 `<role>.boot.json` 의 커밋이 대상과 다르면 실패로 끝난다
- 배포 대상은 `~/<상태 디렉터리>/deploy-target.json` 에 남는다. 감독은 그 커밋과 실제로 뜬 커밋이 다르면 재기동 보고에 경고 줄을 붙인다.
- 감독은 설정 `dev_checkout_dir` 의 `main` 도 읽어, 뜬 커밋과 다르면 경고 줄을 붙인다. 배포 기록이 아예 없던 상태로 운영이 옛 커밋으로 떠 있는 경우는 이쪽이 잡는다. `main` 을 못 읽으면 마지막으로 받아 둔 `origin/main` 으로 비교하고 그 사실을 로그에 남기며, 둘 다 못 읽으면 경고 없이 넘어간다
- 배포와 롤백 모두 턴 안에서는 `nohup` 으로 떼어 돈다. 재기동이 워커를 내리면서 그 턴을 끊어, 턴에 매달린 프로세스는 기동 확인 단계 전에 사라진다

## 이슈 추적 (이어서)

- main 의 ref 갱신은 `.beads/hooks/reference-transaction` 이 본다. pre-commit 이 안 도는 cherry-pick·revert·비ff merge·rebase 도 새 커밋이 origin 쪽 ref 에서 닿지 않으면 거부한다. 운영 체크아웃을 옮기는 autosync·deploy 의 `merge --ff-only`·`checkout -B main <sha>`·`reset` 은 origin 커밋이라 통과한다(두 스크립트는 `core.hooksPath=/dev/null` 로 훅 없이도 돈다)
