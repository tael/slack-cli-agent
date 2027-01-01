# sca 운영 정책 (slack-cli-agent)

2026-12-09 제정. 오늘 하루 동안 드러난 사고(운영 사본과 개발 사본 분리, 손 체리픽 누락, 기동 차단 후 2시간 36분 무응답, 종료 검토 재작성 27.5%)를 기준으로 정리했다. 앞으로 이 문서가 바뀌면 커밋으로 남긴다.

## 1. 변경

- 코드 변경은 origin/main 에서 만든 워크트리의 짧은 브랜치에서 커밋하고 PR 로 넣는다. 개발 체크아웃(~/Jobs/slack-cli-agent)은 main 에 두고, 그 main 에서의 커밋은 pre-commit 훅이 거부한다. 재기동 전 커밋은 필수다(commit_bypass_guard 규칙).
- 한 커밋은 한 목적. 동작 변경과 테스트 변경을 같은 커밋에 두는 것은 허용하되, 무관한 정리는 별도 커밋으로 뺀다.
- 동작을 바꾸는 변경은 계측을 함께 넣는다. 계측 없는 최적화는 효과를 잴 수 없으므로 하지 않는다.

## 1-1. 브랜치 전략과 머지

2026-12-09 추가, 2026-12-10 개정. main 이 유일한 트렁크이고 변경은 PR 머지로만 들어간다. main 직접 커밋을 쓰다 충돌이 잦아 바꿨다.

- main 은 보호 브랜치다. 직접 push 하지 않는다. GitHub 보호 설정은 "Require a pull request before merging" 켬, 승인자 0, 필수 체크 all-green(lint·unit 집계 잡)과 guard-gate, 선형 이력 필수, 대화 해소 필수, force push 금지, 브랜치 삭제 금지, 관리자에게도 적용(enforce_admins)이다. 머지 후 브랜치 자동 삭제와 auto-merge, branch update 를 켰다.
- 관리자 적용을 켜지 않으면 나머지 설정이 효력이 없다. 2026-12-09 까지 main 커밋 25건 중 23건이 직접 push 였다. 설정값 조회로 판정하지 않고 실제로 직접 push 가 거부되는지 확인한다.
- 모든 변경은 feat/*·fix/*·chore/* 짧은 브랜치에서 하고 PR 로 머지한다. 한 PR 은 한 목적이다.
- 머지는 rebase merge 만 쓴다. PR 본문에 변경 요약과 시험 결과를 적는다.
- 머지 조건은 필수 체크(all-green, guard-gate) 통과다. 빨간불이면 원인을 고친 커밋을 그 브랜치에 올려 다시 돌린다. 임계값이나 검사 범위를 줄여 통과시키지 않는다.
- 머지된 브랜치는 머지 직후 지운다. 머지되지 않은 브랜치는 남긴다.
- 배포는 머지 뒤에만 한다. 운영 체크아웃은 로컬 main 브랜치이고 main 에서만 받는다. scripts/deploy.sh 는 인자가 없으면 개발 체크아웃 main 의 HEAD 를 배포하고, 개발 트리가 main 이 아니면 중단한다. 대상이 origin/main 의 조상이 아니면 배포를 거부한다.
- 롤백은 scripts/deploy.sh --to <커밋> 으로 하고, 되돌릴 지점은 deploy-rollback-* 태그로 남긴다. 롤백 대상은 태그나 운영 체크아웃에서 해석하므로 트렁크 조건을 적용하지 않는다.
- 히스토리 재작성과 강제푸시를 하지 않는다. deploy 브랜치는 2026-12-12 에 없앴다(태그 archive/deploy-20261212).

## 2. 배포

- 2026-12-13 부터 머지가 곧 배포다. 각 호스트의 운영 체크아웃에 있는 scripts/autosync.sh 를 launchd(맥, local.sca-autosync)와 systemd 타이머(서버, sca-autosync.timer)가 5분마다 돌린다. 등록은 그 체크아웃에서 tools/register-autosync.sh.
- autosync 한 회차: origin/main 이 옮겨졌고 필수 체크가 success 면(진행 중이거나 실패면 운영 HEAD 이후 구간에서 필수 체크를 통과한 가장 최근 커밋, 최대 30개 조회) 봇마다 deploy-target.json 을 쓰고 운영 체크아웃을 fast-forward 한다. 봇 재기동은 감독의 설치본 갱신 재기동이 유휴 때 한다. 옮긴 뒤 STALE_SEC(기본 3600초)이 지나도 옛 커밋으로 떠 있는 봇은 apply-request 를 쓴다. 모든 봇이 새 커밋으로 뜨면 감독을 커밋당 한 번 재기동한다. 감독 재기동이 실패하면 그 봇만 다음 회차에 다시 시도한다. 로그는 맥 ~/Library/Logs/sca-autosync.log, 서버 journalctl -u sca-autosync.
- autosync 는 롤백 고정(deploy-target.json 의 source 가 rollback), main 이 아니거나 커밋하지 않은 변경이 있는 체크아웃, origin/main 에 없는 커밋, 실패한 필수 체크에서 멈추고 소유자에게 이유마다 한 번 DM 한다.
- autosync 는 fast-forward 전에 운영 체크아웃의 `index.lock` 을 본다. 생긴 지 10분(`AUTOSYNC_LOCK_STALE_SEC`)이 안 됐으면 다음 회차로 미룬다. 더 오래된 잠금은 0바이트이고 여는 프로세스가 없을 때만(`lsof` 로 확인) 상태 디렉터리의 `index.lock.<생성 시각>` 으로 옮기고 반영을 계속한다. 보유 프로세스가 있거나 확인할 수 없거나(`lsof` 없음 포함) 내용이 있으면 그대로 두고 멈춘다. 두 경우 모두 알림에 생성 시각과 보유 프로세스 유무를 적는다.
- 손으로 배포하는 경로는 롤백과 즉시 반영용으로 scripts/deploy.sh 가 남는다. 손으로 체리픽하지 않는다.
- 배포 절차(deploy.sh 의 6단계): 대상 커밋 확인 → 트렁크 확인(대상이 origin/main 의 조상) → 필수 체크 확인(tools/require_checks.sh, 대상 커밋의 필수 체크가 전부 success) → 운영 체크아웃(~/Jobs/slack-cli-agent-ops) 이동(원격 브랜치·태그에 없는 운영 커밋이 있으면 멈춤, 아니면 로컬 main 을 대상으로 옮기고 core.hooksPath 를 .beads/hooks 로 둠, 옛 운영 브랜치 삭제)과 uv sync → 재기동 요청(설치본이 운영 체크아웃이고 감독이 launchd 에 있는 봇 전부에 deploy-target.json 기록, 감독 kickstart, apply-request 마커) → 기동 확인(그 봇 전부의 worker·ingress). ~/.config/slack-cli-agent/deploy-remotes 에 적힌 원격 체크아웃(한 줄에 `<원격 셸 명령 접두어> | <체크아웃 경로> | <봇 디렉터리...>`)도 같은 단계를 scripts/deploy-remote.sh 로 밟는다. 원격 검사는 운영 체크아웃 이동 전에 돌아서, 원격이 거부되면 어느 호스트도 옮기지 않는다. 스크립트는 푸시하지 않는다. main 은 PR 머지로 이미 origin 에 있다.
- 필수 체크가 success 가 아니면 운영 체크아웃을 옮기기 전에 멈춘다. 운영 트리에서 시험을 다시 돌리지 않는다. 롤백(--to)은 트렁크·필수 체크 확인을 건너뛴다.
- 배포 성공 판정은 worker 와 ingress 둘 다 PID 가 바뀌고 각자의 boot.json head 가 대상 커밋과 일치할 때만이다. 재기동 메시지의 "적용 커밋"만 보고 성공이라 하지 않는다.
- 롤백은 deploy.sh --to <커밋> 한 줄로 끝나야 한다. 롤백은 autosync 를 멈춰 두고, 인자 없는 deploy.sh 가 고정을 푼다. 2026-12-09 기준 롤백 지점은 2187da80.
- 운영 체크아웃이 main 이라 감독의 설치본 갱신 재기동(supervisor_auto_apply)이 동작한다. 배포 뒤 감독이 있는 봇은 유휴 때 스스로 재기동한다. 4단계에서 HEAD 가 옮겨진 뒤 5단계 감독 kickstart 전에 감독이 먼저 재기동을 요청할 수 있고, 그러면 재기동이 두 번 일어난다. 6단계가 최종 기동 커밋을 확인한다.

## 3. 재기동

- 재기동 마커(apply-request)는 지금 운영 트리를 다시 띄울 뿐 코드를 바꾸지 않는다. 코드를 바꾸는 경로는 autosync 와 deploy.sh 다. 머지한 변경을 운영에 넣으려고 마커만 쓰면 옛 코드가 다시 뜬다.
- 재기동 결과는 PID 교체 + 기동 커밋(boot.json head) + 운영 HEAD 로 확인한다.
- 감독은 뜬 커밋이 deploy-target.json 의 커밋과 다르면 재기동 보고에 경고 줄을 붙인다. 설정 dev_checkout_dir 가 있으면 그 체크아웃의 main(못 읽으면 origin/main)과도 비교한다. 비어 있으면 이 비교는 하지 않는다.
- 프로필 settings `post_deploy_canary`(기본 끔)를 켜면 감독이 처음 보는 커밋으로 재기동한 뒤 시험 요청 1건(엔진 호출 1회, 모델 `post_deploy_canary_model`)을 가짜 슬랙(`<상태 디렉터리>-canary`)에서 운영과 같은 경로로 돌리고, 실패하면 재기동 보고에 `경고 : 배포 뒤 시험 요청` 줄을 붙인다. 커밋당 1회이고 기록은 `<상태 디렉터리>/post-deploy-canary.json`, 결과는 감독 로그 `배포 뒤 시험 요청 :` 줄이다. 시험 요청이 실패·시간초과(`post_deploy_canary_timeout_sec`)해도 봇은 멈추거나 다시 재기동하지 않는다. 감독은 settings 를 시작할 때 한 번만 읽으므로 켠 뒤 감독을 재기동해야 한다. 감독이 한 배포 뒤처져 뜨는 autosync 경로에서는 이 기능을 넣은 배포 자체는 시험되지 않는다.
- 재기동 실패는 자동 재시도한다. 지수 백오프, 상한 횟수, 원인이 사라지면 자동 kickstart. 재시도하지 않고 알림만 하고 끝내는 것은 금지.

## 4. 장애

- 기동 전 점검이 막히면(예: 2차 엔진 실행 파일 부재) 감독이 원인 표식을 읽어 알림에 싣고, 원인이 사라지는지 주기적으로 재점검한다.
- 봇 무응답 판정: 새 요청이 30분 넘게 처리되지 않고 대기 중이면 장애로 본다. 사용자가 알아채기 전에 알린다.
- 장애 보고에는 마지막 정상 응답 시각, 원인, 복구 여부, 잃은 요청이 있었는지를 적는다.

## 5. 가드와 임계값

- 가드 모드(block/log), 임계값, 재시도 상한의 변경은 사용자 승인 후에만 한다. 자동으로 건드리지 않는다.
- 종료 검토처럼 비중이 큰 장치는 비중을 수치로 먼저 제시하고, 완화는 가장 영향 큰 항목 하나만, 일주일 뒤 재측정을 전제로 한다.

## 6. 측정

- 성능 변경은 전후를 같은 조건(같은 표본 기간, 같은 지표)으로 잰다. 기준값은 이 문서에 남긴다.
- 2026-12-09 기준값: 턴 elapsed 중위 130.6초, 왕복 1,420회 중 도구 2건 이상 묶음 265회(18.7%), 왕복당 model_api 약 7.65초, 종료 검토 27.48%, 훅 2.73%, 도구 14.38%.
- 다음 측정: 2026-12-16, 왕복 묶음 비율과 턴 elapsed.

## 7. 기록

- 운영 절차는 이 문서와 docs/dev-workflow.md에 적고, 변경 이력은 커밋 메시지로 남긴다.
- "적용했다"는 보고는 항상 실제 가동 증거(로그 한 줄, PID, 커밋 해시)와 함께한다.

## 8. 이슈 매니저

동작 규칙은 [WORKFLOW.md](../WORKFLOW.md)의 "이슈 매니저" 절을 따른다. 해당 장비의 운영 체크아웃에서 실행하며, `gh` 로그인과 `claude` 로그인이 완료되어 있어야 한다.

- 사전 확인: `.venv/bin/python tools/issue_manager.py --dry-run`은 선정 순서만 출력하고 상태를 변경하지 않는다. `--once` 옵션은 1회차만 실행한다
- `--dry-run`은 점검 대상도 출력하며, 점검용 Claude 출력은 `logs/`의 `triage-*` 파일에 저장된다. 다시 점검하게 하려면 대상에 남은 `sca-triage` 표식 댓글을 삭제하고 데몬을 재시작한다.
- 설치: `SCA_HOST_ALIAS=<별칭> tools/register-issue-manager.sh`를 실행한다. 데몬은 봇 이름을 읽지 않으므로 봇이 없는 장비도 같은 방법으로 설치한다(소유자 보고는 `tools/agent_bus_issue_bridge.py` 가 보내며 봇이 있는 장비에서만 돈다). 별칭은 `host:` 라벨로 공개되므로 컴퓨터 이름은 사용하지 않는다. 등록 스크립트는 이 체크아웃의 `core.hooksPath` 가 비어 있으면 `.beads/hooks` 로 설정한다(커밋·푸시 전 검사가 돌게 하는 설정). `--print` 옵션은 설정 파일만 출력하고 아무것도 바꾸지 않는다. 데몬도 회차마다 이 설정이 없으면 채우고 로그에 남기므로 이미 등록한 장비는 재등록하지 않아도 된다
- 동시 실행 수: `SCA_HOST_ALIAS=<별칭> SCA_CONCURRENT_RUNS=<개수> tools/register-issue-manager.sh` 로 정한다. 값 없이 다시 등록하면 서비스 파일에 있던 값을 유지하고, 정한 적이 없으면 1건이다. 1건으로 되돌릴 때는 `SCA_CONCURRENT_RUNS=1` 을 준다. 중지하면서 plist 를 삭제하면 값도 없어진다
- 임시 추가 데몬(`--state-dir` 과 `SCA_HOST_ALIAS` 를 따로 준 데몬)을 설정값으로 옮기는 순서: ① 추가 데몬마다 중지한다(실행 중이던 이슈는 release 되지 않고 30분 뒤 다른 세션이 이어받는다. 바로 이어받게 하려면 끝나기를 기다린 뒤 중지한다) ② 추가 데몬의 상태 디렉터리와 서비스(또는 직접 띄운 프로세스)를 지운다 ③ 기본 데몬을 `SCA_CONCURRENT_RUNS=<추가 데몬 수 + 1>` 로 다시 등록한다 ④ 로그에 `맡음:` 이 그 수만큼 나오고 `needs-host:<별칭>` 이슈도 맡는지, 소유자 보고에 `[멈춤 의심]` 이 없는지 본다. 상한은 메모리(남은 3GiB 미만이면 새 이슈를 맡지 않음)와 `wip` 5건이 따로 막는다
- 리눅스에서는 systemd user 서비스로 동작한다. 로그인하지 않은 상태에서도 실행되도록 하려면 `loginctl enable-linger`를 활성화한다
- 서비스 파일에 `OOMPolicy=continue` 가 들어 있어, 시험 등 자식이 메모리 부족으로 종료돼도 데몬은 남아 결과를 판정한다. 시험 프로세스 수는 `tools/checks.sh` 가 코어와 메모리(컨테이너 상한 포함)로 정하고(최대 12), `SCA_PYTEST_WORKERS` 를 서비스 환경 변수로 주면 그 값이 우선한다. 이미 등록한 장비는 `tools/register-issue-manager.sh` 를 다시 실행해 서비스 파일을 갱신한다
- 데몬이 실행 중 비정상 종료(OOM kill, 강제 종료)로 다시 뜨면 이어 맡는 이슈를 실패 1회로 집계한다. 반복되면 진단과 재시도 간격이 적용된다. 정상 종료 신호나 새 코드 반영으로 다시 뜬 경우는 세지 않는다
- 중지(맥): `launchctl bootout gui/$(id -u)/local.sca-issue-manager`를 실행한 뒤 `~/Library/LaunchAgents/local.sca-issue-manager.plist`를 삭제한다
- 중지(리눅스): `systemctl --user disable --now sca-issue-manager.service`를 실행한다
- 장기간 사용하지 않을 때는 `~/.local/state/sca/issue_manager/round.json`도 삭제한다. 해당 파일이 남아 있으면 소유자 보고에 `[멈춤 의심]`이 1회 출력된다
- 서비스를 중지해도 할당받은 이슈는 release하지 않는다. 다시 시작하면 이어서 처리하며, 시작하지 않으면 30분 뒤 다른 장비가 할당받을 수 있다
- 상태 확인: 맥은 `launchctl print gui/$(id -u)/local.sca-issue-manager`, 리눅스는 `systemctl --user status sca-issue-manager`로 확인한다
- 로그: 맥은 `~/Library/Logs/sca-issue-manager.log`, 리눅스는 `journalctl --user -u sca-issue-manager`에서 확인한다. Claude 출력은 `~/.local/state/sca/issue_manager/logs/`에, 워크트리는 같은 디렉터리의 `worktrees/`에 저장한다. 모두 자동으로 삭제하지 않는다
- 코드 갱신: 운영 체크아웃의 HEAD가 변경되면 회차 경계에서 종료되고, 서비스 관리자가 새 코드로 다시 시작한다
- 봇이 없는 장비: 이 체크아웃을 가리키는 이슈 매니저 서비스 파일이 있으면 `scripts/autosync.sh`가 봇 없이도 필수 체크를 통과한 origin/main으로 체크아웃을 옮긴다. 이슈 매니저를 실행하는 사용자로 `tools/register-autosync.sh`를 실행해 autosync를 등록한다. 리눅스에서 root가 아니면 systemd user 타이머로 등록되며 로그는 `journalctl --user -u sca-autosync`에서 확인한다. 봇이 없으면 멈춘 이유를 소유자 DM 없이 로그에만 남긴다. 봇도 이슈 매니저도 없으면 아무 일도 하지 않는다
- 연습 실행: 연습 저장소를 clone한 체크아웃에서 `SCA_GH_REPO=<OWNER/NAME>`과 `--state-dir <다른 디렉터리>`를 지정해 `--once`로 실행한다
