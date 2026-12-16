# 발신 경로

봇이 슬랙에 내는 메시지는 채널별 `rich` 설정이 갈림길이다. 설정하지 않은 채널의 기본값은 true 다.

| `rich` | 렌더 경로 |
| --- | --- |
| true | 답변 마크다운을 그대로 `markdown` 블록 하나에 넣어 보낸다 |
| false | mrkdwn 으로 낮춘다. 표는 불릿이 되고 `**` 는 `*` 가 된다 |

rich 채널의 블록 구성은 두 가지뿐이다.

- 본문 전체를 담은 `markdown` 블록 1개
- 답변 끝의 인용줄을 옮긴 `context` 블록 1개. 3줄 이하이고 120자 이하일 때만

`markdown` 블록 안의 표는 슬랙 서버가 네이티브 table 블록으로 펼친다. 그래서 표를
내려고 `table` 블록을 직접 만들 필요가 없다. 파이프 표를 그대로 쓰면 된다.

## 지금 못 내는 것

발신 경로가 `markdown` 과 `context` 만 만든다. 그래서 아래는 통로가 없다.

    card · carousel · container · data_table · data_visualization
    plan · task_card · actions · context_actions · header · divider

**블록 JSON 을 그대로 통과시키는 경로가 생기기 전까지는 위 목록의 블록을 답변에
쓰겠다고 말하지 않는다.** 만들어도 안 나간다. 미리보기 링크로 보여 주는 것은 된다.

## 분할

- 답변은 블록 예산으로 나뉜다. `markdown` 블록은 서버에서 펼쳐지므로 원문 길이가
  아니라 펼쳐진 블록 수가 한도에 걸린다
- 표 한가운데에서 잘리면 머리글 없는 조각이 파이프 그대로 렌더링된다. 분할기가 이것을
  피하고, 분할 결과를 검사해 문제가 있으면 안전한 분할로 되돌린다

## 갱신과 진행 표시

- 스트리밍 API 는 assistant 기능을 켠 앱에만 열려 있다. 봇은 게시 후 `chat.update` 로
  갱신하고 완료 시 그 메시지를 삭제한다

## 게시 전 점검

- 블록 페이로드는 `python3 -I "$SCA_STATE_DIR/skills/installed/block-kit/scripts/bk.py" validate` 로
  따로 검증한다. 문체 점검은 블록 구조를 보지 않는다
