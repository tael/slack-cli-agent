---
name: block-kit
description: 슬랙에 낼 메시지를 Block Kit 으로 어떻게 표현할지 정하고 페이로드를 만든다. 들어온 초안·표·수치·상태 보고를 최적의 블록 구성으로 바꾼다. 트리거 - "블록키트", "블록 킷", "Block Kit", "슬랙 메시지 예쁘게", "리치포맷", "블록으로 바꿔", "표로 내", "카드로 내", "미리보기 링크".
---

# 블록키트

슬랙 메시지의 표현 형태를 정하는 스킬이다. 공식 `block-kit` 스킬이 스펙과 검증을
맡고, 이 스킬은 무엇을 고를지와 이 봇에서 어떻게 나가는지를 맡는다.

## 이 스킬이 하는 일과 넘기는 일

| 일 | 담당 |
| --- | --- |
| 내용의 형태에서 블록 종류를 고른다 | 이 스킬, `references/choosing.md` |
| 과잉 장식을 막는다 | 이 스킬, `references/choosing.md` |
| 이 봇의 발신 경로와 제약 | 이 스킬, `references/environment.md` |
| 조용히 잘리는 한도와 오판 | 이 스킬, `references/pitfalls.md` |
| 블록·요소의 정확한 스키마 | 공식 스킬 |
| `blocks.validate` 호출 절차 | 이 스킬의 `"$SCA_STATE_DIR/skills/installed/block-kit/scripts/bk.py"`, 또는 공식 스킬 |
| 기존 JSON 수정 시 id 보존 | 공식 스킬의 Modification Mode |

공식 스킬 본문은 `$SCA_STATE_DIR/skills/installed/block-kit/official/SKILL.md` 에 있고
패턴 7종은 `$SCA_STATE_DIR/skills/installed/block-kit/official/references/common-patterns.md` 에 있다. 스키마가
필요해지는 시점에 그 파일을 읽는다. 처음부터 읽지 않는다.

공식 스킬 본문은 `slack:slack-cli` 와 `slack:slack-api` 스킬을 참조하는데 이 봇에는
설치돼 있지 않다. Web API 호출은 `"$SCA_STATE_DIR/skills/installed/block-kit/scripts/bk.py"` 나 curl 로 한다.

## 작업 순서

### 1. 리치로 올릴지부터 판정한다

기본값은 지금 쓰는 평문 마크다운이다. `references/choosing.md` 의 판정표에 걸리는
것만 블록으로 올린다. 걸리는 것이 없으면 이 스킬은 "블록으로 안 바꾼다" 로 끝난다.
블록을 쓸 수 있다는 것이 써야 한다는 뜻이 아니다.

### 2. 표면을 정한다

메시지·모달·홈 탭에 따라 쓸 수 있는 블록이 다르다. 봇이 내는 것은 거의 전부
메시지다. `markdown` 블록은 메시지 전용이고 `alert` 는 모달 전용이다.

### 3. 블록 구성을 짠다

`references/choosing.md` 의 판정표로 주 블록을 고르고, 뼈대가 필요하면 템플릿을 본다.

    $SCA_STATE_DIR/skills/installed/block-kit/assets/templates.json    템플릿 20종 원본 JSON

    python3 -I "$SCA_STATE_DIR/skills/installed/block-kit/scripts/bk.py" templates              템플릿 목록
    python3 -I "$SCA_STATE_DIR/skills/installed/block-kit/scripts/bk.py" templates 06-table     한 개의 JSON 과 Builder 링크

템플릿 20종은 `blocks.validate` 를 통과하도록 고친 것이다. 고친 사유는
`references/pitfalls.md` 의 `raw_number` 항목과 `plan` 항목에 있다. **템플릿을
베껴 쓰더라도 검증을 건너뛰지 않는다.**

### 4. JSON 을 만든다

기억으로 필드를 쓰지 않는다. 템플릿에 없는 블록·필드를 쓸 때는 공식 스킬의
Source of Truth 절차대로 `docs.slack.dev` 의 해당 페이지를 읽고 쓴다.

메시지에는 최상위 `text` 를 항상 함께 채운다. 알림과 스크린 리더가 그것을 읽는다.
`blocks.validate` 는 이것이 없어도 통과시키므로 검증에 기대면 안 된다.

### 5. 검증한다

    python3 -I "$SCA_STATE_DIR/skills/installed/block-kit/scripts/bk.py" validate 페이로드.json

인증이 필요 없다. 오류는 JSON Pointer 로 위치가 나온다. 검증 없이 페이로드를
확정하지 않는다. 한도 초과와 잘못된 필드는 슬랙이 오류 없이 잘라내므로 게시 후에는
무엇이 빠졌는지 알아내기 어렵다.

### 6. 낸다

    python3 -I "$SCA_STATE_DIR/skills/installed/block-kit/scripts/bk.py" preview 페이로드.json

미리보기가 목적이면 이 Builder 링크를 준다. 링크의 JSON 은 URL 프래그먼트에 실려
브라우저에서만 해석되고 서버로 전송되지 않는다. 실제 게시는 `references/environment.md` 의
발신 경로를 본다.

## 하지 않는 것

- 차트를 이미지로 만들지 않는다. `data_visualization` 블록을 쓴다
- 좌측 색 막대를 블록으로 만들려 하지 않는다. `attachments[].color` 뿐이다
- 한 메시지에 블록 종류를 늘어놓지 않는다. 판정표에 걸린 것 하나가 주 블록이다
