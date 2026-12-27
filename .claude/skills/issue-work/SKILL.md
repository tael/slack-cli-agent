---
name: issue-work
description: 이 저장소의 GitHub Issue 작업을 시작·중단·종료할 때 쓴다. "이슈 작업", "이슈 맡아", "다음 이슈", claim, release 요청에 쓴다.
---

# 이슈 작업 절차

자세한 규칙은 [WORKFLOW.md](../../../WORKFLOW.md) 를 따른다. 여기에 복사하지 않는다.

봇은 모든 claim·release 앞에 `SCA_CLAIM_SESSION_ID=<봇 프로필 이름>-<이슈 스레드 ts>` 를 붙인다. 턴이 바뀌면 엔진 세션 ID 가 바뀔 수 있다. 봇의 claim 은 30분 뒤 만료되므로 작업을 이어 가는 턴마다 `claim <번호>` 를 다시 실행해 갱신한다. 만료되면 이슈 매니저가 이어받는다.

1. 이슈 고르기: 열려 있고 `wip`·`epic`·`status:blocked` 라벨이 없는 이슈
2. claim: `python3 tools/issue_claim.py claim <번호>`. 종료 코드가 0 이 아니면 시작하지 않는다
   - 3 은 맡을 수 없음, 2 는 확인 불가
   - `wip` 는 한 세션이 지금 맡아 작업 중, `assignee:<작업 주체>`(봇 프로필 이름 또는 `claude-code`) 는 맡은 작업 주체
   - `claim <번호> --lease`: 갱신 주체가 있을 때만 쓴다(`SCA_HOST_ALIAS` 필요, `host:<별칭>` 라벨). `renew <번호>` 로 갱신하지 않으면 30분 뒤 다른 세션이 이어받는다
   - `check <번호>`: push·머지·종결·운영 반영 직전에 실행한다. 0 이 아니면 멈춘다(3 은 내 것이 아님, 2 는 확인 불가)
3. 계획 댓글
4. 구현·시험
5. PR: 운영 확인이 필요하면 `Refs #N`, 문서·시험만 바꿨으면 `Closes #N`
6. 머지·운영 반영
7. 결과 확인
8. 닫기: 운영 확인이 필요한 작업은 확인 뒤 닫는다
9. release: `python3 tools/issue_claim.py release <번호> --next "<다음 할 일>"`
   - 닫은 뒤, 작업을 멈출 때, 세션을 끝낼 때 실행한다. 닫힌 이슈는 `--next` 를 생략할 수 있다
   - 외부 조치 대기: release 후 `status:blocked` 라벨과 `소유자 조치: <원인> → <할 일>` 줄
   - `--next` 문장과 댓글에 로컬 경로·개인정보를 쓰지 않는다
   - 다른 세션 것은 그 세션이 끝난 것을 확인했을 때만 `--force` 로 해제한다
